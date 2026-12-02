"""Map a repo you didn't write: its REST calls, who calls what, and which version each piece belongs to.

    python3 -I blackbox.py build app [--ref origin/main] [--fetch]   # snapshot the repo at a ref
    python3 -I blackbox.py snapshots app
    python3 -I blackbox.py rest app [--family gmail] [--version app.v1] [--kind call] [--commit C]
    python3 -I blackbox.py trace app gmail [--depth 6]                # each matching REST call, up to its entry points
    python3 -I blackbox.py callers app fetch_message [--depth 3]
    python3 -I blackbox.py diff app <commit-a> <commit-b>             # REST calls added and removed

A build checks the repo out at the ref into its own sparse worktree (the paths in repos.json, so your
checkout isn't touched), indexes it with CodeGraph (tree-sitter + SQLite: functions, classes, calls,
imports), finds every REST call site and served route with ast-grep, and labels every file with a
version from repos.json's `versions` (the first entry whose globs match). The snapshot is kept per
commit in ~/.cache/blackbox/<repo>/<commit>/, so two refs can be compared instead of overwritten.

Config: ~/.claude/blackbox/repos.json. Needs CodeGraph (`--install` below) and ast-grep.
    python3 -I blackbox.py --install                                   # @colbymchenry/codegraph, pinned
Standard library only.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codegraph_build as cgb  # noqa: E402  shared unit
import discover  # noqa: E402
import faces  # noqa: E402
import timeline  # noqa: E402
import who_reads
from code_graph import Graph, Link  # noqa: E402  shared unit
from pyvalue import Module  # noqa: E402  shared unit

CONFIG = Path(os.environ.get("BLACKBOX_CONFIG", Path.home() / ".claude/blackbox/repos.json"))
CACHE = Path(os.environ.get("BLACKBOX_CACHE", Path.home() / ".cache/blackbox"))
CALLABLE = ("function", "method")
# Google API discovery resources, by the last resource name before the verb.
GOOGLE_RESOURCES = {
    "messages": "gmail",
    "threads": "gmail",
    "labels": "gmail",
    "history": "gmail",
    "drafts": "gmail",
    "files": "drive",
    "permissions": "drive",
    "revisions": "drive",
    "drives": "drive",
    "changes": "drive",
    "comments": "drive",
    "events": "calendar",
    "calendarList": "calendar",
    "calendars": "calendar",
    "acl": "calendar",
    "members": "directory",
    "groups": "directory",
    "activities": "reports",
}
HOST_FAMILIES = (
    ("gmail.googleapis.com", "gmail"),
    ("/calendar/v3", "calendar"),
    ("/drive/v3", "drive"),
    ("/drive/v2", "drive"),
    ("/admin/directory", "directory"),
    ("/upload/drive", "drive"),
    ("zoom.us", "zoom"),
    ("atlassian.net", "confluence"),
    ("api.atlassian.com", "confluence"),
    ("/wiki/rest/api", "confluence"),
    ("/wiki/api/v2", "confluence"),
    ("api.zoom", "zoom"),
    ("/gmail/", "gmail"),
    ("googleapis.com/drive", "drive"),
    ("www.googleapis.com/calendar", "calendar"),
    ("slack.com/api", "slack"),
    ("salesforce", "salesforce"),
    ("databricks", "databricks"),
    ("/api/2.", "databricks"),
    ("/api/", "http"),
)
HTTP_VERBS = ("get", "post", "put", "patch", "delete", "head", "request", "stream")
# A receiver that is an HTTP session or client (self._session.get(url), self.client.post(url)), not a dict.
SESSION_RECEIVER = re.compile(r"(^|\.)_?(session|sess|http|http_client|httpx_client|client|rest_client)$", re.I)

# ast-grep rules: (kind, language, pattern or inline rule). `call`: this code calls out; `serves`: a
# route this code answers; `literal`: a URL or API path written in the code.
PY_CALLS = (
    ("google", "$X.execute()"),
    ("http", "requests.$M($$$)"),
    ("http", "httpx.$M($$$)"),
    ("http", "$C.request($$$)"),
    ("databricks", "$C.do($M, $P, $$$)"),
    ("http", "urlopen($$$)"),
)
TS_CALLS = (("http", "fetch($$$)"), ("http", "axios.$M($$$)"))
LITERAL_RULE = """
id: url
language: {lang}
rule:
  kind: string
  regex: "^[rbfu]*[\\"'`](https?://|/api/|/batch/|/[a-z0-9_-]+/v[0-9])"
"""


@dataclass(frozen=True)
class RestHit:
    kind: str  # call, serves, literal
    family: str  # gmail, drive, calendar, databricks, http, slack, ...
    method: str  # users.messages.list, GET, POST, ...
    target: str  # the path or URL text, or the call's receiver
    file: str
    line: int
    text: str
    version: str = ""
    node_id: str = ""
    function: str = ""
    via: str = ""  # the wrapper function a call goes through, when it's resolved through one


SCANNER_FILES = ("faces.py", "table_io.py", "pyvalue.py", "dab_jobs.py", "codegraph_build.py")
# What in this file shapes a snapshot (not the commands that read one): its source is part of the version.
SCANNER_PARTS = ("GOOGLE_RESOURCES", "HOST_FAMILIES", "HTTP_VERBS", "SESSION_RECEIVER", "PY_CALLS", "TS_CALLS",
                 "LITERAL_RULE", "ROUTE_VERBS", "PATH_PARAM", "METHOD_PARAM", "AMBIGUOUS_RESOURCES", "version_of",
                 "family_of", "_call_before_execute", "google_method", "split_args", "http_method", "python_routes",
                 "scan_rest", "join_router_prefixes", "evaluate_targets", "param_names", "resolve_wrappers", "enclosing",
                 "build", "write_map")


def scanner_version() -> str:
    """A hash of the code that builds a snapshot (the scanning modules, and the scan functions and constants
    here): snapshots built by different versions don't compare. Editing a command that only reads snapshots
    doesn't change it."""
    import hashlib
    import inspect

    here = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for f in SCANNER_FILES:
        h.update((here / f).read_bytes())
    mod = sys.modules.get(__name__) or sys.modules["__main__"]
    for name in SCANNER_PARTS:
        obj = getattr(mod, name)
        text = inspect.getsource(obj) if callable(obj) else repr(sorted(obj) if isinstance(obj, (set, frozenset)) else obj)
        h.update(text.encode())  # a set's order changes between runs, so it's hashed sorted
    return h.hexdigest()[:12]


def load_config(path: Path = CONFIG) -> dict:
    return json.loads(path.read_text())


DEFAULTED: set[str] = set()
DEFAULT_PATHS = ["/*", "!**/tests/**", "!**/test/**", "!**/node_modules/**", "!**/.venv/**"]


known_folder = who_reads.known_folder   # one copy, in the lighter module


def repo_config(name: str, config: dict | None = None) -> dict:
    """A repo's build settings: its repos.json entry, else defaults for any git repo the reuse skill knows (or a
    folder): the whole repo but tests and node_modules, at origin/main, no versions. Add an entry for sparse
    paths, another ref, or versions."""
    repos = (config or load_config())["repos"]
    if name in repos:
        return repos[name]
    folder = known_folder(name)
    if not folder or not (folder / ".git").exists():
        sys.exit(f"no repo {name!r} in {CONFIG} or in the reuse skill's repo lists, and not a git folder: one of "
                 f"{', '.join(sorted(repos))}")
    if name not in DEFAULTED:   # said once per run
        DEFAULTED.add(name)
        print(f"{name}: not in {CONFIG}; using defaults ({folder}, origin/main, whole repo but tests)", file=sys.stderr)
    return {"path": str(folder), "ref": "origin/main", "paths": DEFAULT_PATHS, "versions": []}


def version_of(path: str, versions: list[dict]) -> str:
    """The first version whose globs match a repo-relative path; empty when none does."""
    for v in versions:
        if any(fnmatch.fnmatch(path, g) for g in v["globs"]):
            return v["id"]
    return ""


def family_of(text: str) -> str:
    low = text.lower()
    for needle, fam in HOST_FAMILIES:
        if needle.lower() in low:
            return fam
    return "http"


AMBIGUOUS_RESOURCES = {"labels": ("gmail", "drive")}  # Gmail labels and Drive labels share the name


def _call_before_execute(text: str) -> tuple[str, str]:
    """(receiver, verb) of the call right before the last `.execute()`: `a.b().c(x).execute()` -> ("a.b()", "c")."""
    head = text[: text.rfind(".execute(")].rstrip()
    if not head.endswith(")"):
        return head, ""
    depth = 0
    for i in range(len(head) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(head[i], 0)
        if depth == 0:
            m = re.search(r"([A-Za-z_]\w*)\s*$", head[:i])
            if not m:
                return head[:i], ""
            return head[: m.start()].rstrip(". \t"), m.group(1)
    return head, ""


def google_method(text: str, file: str = "") -> tuple[str, str]:
    """(family, resource.verb) for a Google API discovery call `...resource().verb(...).execute()`."""
    receiver, verb = _call_before_execute(text)
    # The receiver's own chain: `lambda: self._messages` -> messages; `svc.users().messages()` -> users.messages
    tail = re.split(r"[\s:,(=]", receiver.replace("()", ""))[-1]
    names = [n.lstrip("_") for n in tail.split(".") if n and n != "self"]
    resources = [n for n in names if n in GOOGLE_RESOURCES or n == "users"]
    fam = ""
    for n in reversed(resources):
        if n in AMBIGUOUS_RESOURCES:
            fam = next((f for f in AMBIGUOUS_RESOURCES[n] if f in file.lower()), "")
        else:
            fam = GOOGLE_RESOURCES.get(n, "")
        if fam:
            break
    if not fam and verb in ("getProfile", "watch", "stop") and "users" in resources:
        fam = "gmail"
    chain = ".".join(dict.fromkeys(resources))
    return (fam or "google"), f"{chain}.{verb}".strip(".")


def split_args(args: str) -> list[str]:
    """A call's top-level arguments: commas inside brackets or quotes don't split."""
    out, cur, depth, quote = [], [], 0, ""
    for i, ch in enumerate(args):
        if quote:
            cur.append(ch)
            if ch == quote and args[i - 1] != "\\":
                quote = ""
            continue
        if ch in "\"'`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break  # the call's own closing paren
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    return out + ([tail] if tail else [])


def http_method(kind: str, text: str) -> tuple[str, str, str]:
    """(family, method, target) for an HTTP call's text."""
    m = re.match(r"\s*(?:[\w.$]*\.)?(\w+)\s*\((.*)", text, re.S)
    name, args = (m.group(1), m.group(2)) if m else ("", text)
    parts = split_args(args)
    if kind == "databricks" or name in ("request", "do"):
        method = parts[0].strip("'\"").upper() if parts else "REQUEST"
        target = parts[1] if len(parts) > 1 else ""
    else:
        method = name.upper() if name.lower() in HTTP_VERBS + ("fetch",) else name or "FETCH"
        target = parts[0] if parts else ""
    target = target[:160]
    fam = "databricks" if kind == "databricks" else family_of(target)
    return fam, method, target


def ast_grep(pattern: str, lang: str, root: Path) -> list[dict]:
    proc = subprocess.run(
        ["ast-grep", "run", "-p", pattern, "-l", lang, "--json=compact", "."],
        cwd=root,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout or "[]")


def ast_grep_rule(rule: str, root: Path) -> list[dict]:
    proc = subprocess.run(
        ["ast-grep", "scan", "--inline-rules", rule, "--json=compact", "."],
        cwd=root,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout or "[]")


def _line(m: dict) -> int:
    return int(m["range"]["start"]["line"]) + 1


ROUTE_VERBS = {v.upper() for v in HTTP_VERBS} | {"ROUTE", "API_ROUTE", "WEBSOCKET"}


def python_routes(path: Path, rel: str) -> list[RestHit]:
    """Routes a Python file serves: decorators `@<router>.<verb>("/path", ...)` (FastAPI, Flask, Starlette),
    read with Python's own parser, so comments and line breaks inside the call don't matter."""
    try:
        text = path.read_text(errors="replace")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return []
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in n.decorator_list:
            if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)):
                continue
            verb = d.func.attr.upper()
            if verb not in ROUTE_VERBS:
                continue
            arg = d.args[0] if d.args else next((k.value for k in d.keywords if k.arg == "path"), None)
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                continue
            recv = ast.unparse(d.func.value)
            out.append(RestHit("serves", "route", verb, arg.value, rel, d.lineno, f"@{recv}.{d.func.attr}({arg.value!r}) {n.name}"))
    return out


def scan_rest(root: Path) -> list[RestHit]:
    """Every REST call site, served route and URL literal under root, by ast-grep."""
    hits: list[RestHit] = []
    seen: set[tuple[str, int, str]] = set()

    def add(h: RestHit) -> None:
        key = (h.file, h.line, h.kind)
        if key not in seen:
            seen.add(key)
            hits.append(h)

    for kind, pat in PY_CALLS:
        for m in ast_grep(pat, "python", root):
            text = " ".join(m["text"].split())
            if kind == "google":
                fam, method = google_method(text, m["file"])
                add(RestHit("call", fam, method, method.rsplit(".", 1)[0], m["file"], _line(m), text[:200]))
            else:
                name = re.match(r"\s*[\w.]*?\.?(\w+)\s*\(", text)
                if kind == "http" and name and name.group(1)[:1].isupper():
                    continue  # requests.HTTPError(...), httpx.Client(...): not a call out
                fam, method, target = http_method(kind, text)
                add(RestHit("call", fam, method, target, m["file"], _line(m), text[:200]))
    for m in ast_grep("$S.$M($U, $$$)", "python", root) + ast_grep("$S.$M($U)", "python", root):
        text = " ".join(m["text"].split())
        r = re.match(r"([\w.\[\]'\"]+)\.(get|post|put|patch|delete|head|request)\(", text)
        if not r or not SESSION_RECEIVER.search(r.group(1)) or r.group(1).split(".")[0] in ("requests", "httpx"):
            continue
        first = split_args(text.split("(", 1)[1])[:1]
        if not first or not re.search(r"^[rbf]*[\"'].*(https?://|/)|^(url|path|endpoint|full_url|uri)\w*$|_url$|_path$",
                                      first[0].strip(), re.I):
            continue
        fam, method, target = http_method("http", text)
        add(RestHit("call", fam, method, target, m["file"], _line(m), text[:200]))
    for lang in ("typescript", "tsx"):
        for kind, pat in TS_CALLS:
            for m in ast_grep(pat, lang, root):
                text = " ".join(m["text"].split())
                fam, method, target = http_method(kind, text)
                add(RestHit("call", fam, method, target, m["file"], _line(m), text[:200]))
    for rel in sorted({str(f.relative_to(root)) for f in root.rglob("*.py") if ".git" not in f.parts}):
        for h in python_routes(root / rel, rel):
            add(h)
    for lang in ("typescript", "tsx", "javascript"):  # Express, Fastify, Hono style: router.get("/path", ...)
        for m in ast_grep("$R.$M($P, $$$)", lang, root):
            text = " ".join(m["text"].split())
            r = re.match(r"(\w+)\.(get|post|put|patch|delete|all|use)\(\s*[\"'`](/[^\"'`]*)[\"'`]", text)
            if r and re.search(r"(router|app|server|api|route)", r.group(1), re.I):
                add(RestHit("serves", "route", r.group(2).upper(), r.group(3), m["file"], _line(m), text[:200]))
    for lang in ("python", "typescript", "tsx"):
        for m in ast_grep_rule(LITERAL_RULE.format(lang=lang), root):
            text = m["text"].strip()
            if (m["file"], _line(m), "call") in seen or (m["file"], _line(m), "serves") in seen:
                continue
            value = text.strip("rbfu\"'`")
            add(RestHit("literal", family_of(value), "", value[:160], m["file"], _line(m), text[:200]))
    return hits


def param_names(signature: str | None) -> list[str]:
    inner = (signature or "").strip()
    inner = inner[inner.find("(") + 1 :] if "(" in inner else inner
    names = []
    for a in split_args(inner):
        n = re.split(r"[:=]", a, maxsplit=1)[0].strip().lstrip("*")
        if n and n not in ("self", "cls") and re.fullmatch(r"\w+", n):
            names.append(n)
    return names


PATH_PARAM = re.compile(r"(url|path|endpoint|uri|route|[a-z_]*_(url|path|endpoint))")
METHOD_PARAM = re.compile(r"(method|http_method|verb)")


def join_router_prefixes(root: Path, hits: list[RestHit]) -> list[RestHit]:
    """A served route's full path: the prefix of the router it's declared on (`router = APIRouter(prefix=
    "/x")`, Flask's `Blueprint(url_prefix=)`) joined to the decorator's path. An app-level prefix
    (`include_router(router, prefix=...)`) is joined when the include is in the same file."""
    prefixes: dict[str, dict[str, str]] = {}
    out = []
    for h in hits:
        if h.kind != "serves" or not h.file.endswith(".py"):
            out.append(h)
            continue
        if h.file not in prefixes:
            found: dict[str, str] = {}
            try:
                tree = ast.parse((root / h.file).read_text(errors="replace"))
            except (OSError, SyntaxError):
                tree = ast.parse("")
            for n in ast.walk(tree):
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and len(n.targets) == 1 \
                        and isinstance(n.targets[0], ast.Name):
                    for k in n.value.keywords:
                        if k.arg in ("prefix", "url_prefix") and isinstance(k.value, ast.Constant):
                            found[n.targets[0].id] = str(k.value.value)
            for n in ast.walk(tree):  # app.include_router(router, prefix="/api") in the same file
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "include_router" \
                        and n.args and isinstance(n.args[0], ast.Name):
                    for k in n.keywords:
                        if k.arg == "prefix" and isinstance(k.value, ast.Constant):
                            found[n.args[0].id] = str(k.value.value) + found.get(n.args[0].id, "")
            prefixes[h.file] = found
        recv = re.match(r"@(\w+)\.", h.text)
        pre = prefixes[h.file].get(recv.group(1), "") if recv else ""
        target = (pre.rstrip("/") + "/" + h.target.lstrip("/")).rstrip("/") if pre else h.target
        out.append(RestHit(h.kind, h.family, h.method, target or "/", h.file, h.line, h.text, via=h.via))
    return out


def evaluate_targets(root: Path, hits: list[RestHit]) -> list[RestHit]:
    """An HTTP call's target, evaluated (pyvalue) when it isn't a plain literal: f-strings, names, `+`."""
    mods: dict[str, Module] = {}
    out = []
    for h in hits:
        if h.kind != "call" or h.family not in ("http", "databricks") or not h.target or h.target[:1] in "\"'":
            out.append(h)
            continue
        if h.file not in mods:
            try:
                mods[h.file] = Module.parse((root / h.file).read_text(errors="replace"))
            except OSError:
                mods[h.file] = Module.parse("")
        mod = mods[h.file]
        funcs = [n for n in ast.walk(mod.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        value = ""
        head = re.match(r"\s*([\w.$]+)\s*\(", h.text)
        for n in ast.walk(mod.tree):
            if isinstance(n, ast.Call) and n.lineno == h.line and (n.args or n.keywords) and (
                    head is None or ast.unparse(n.func).replace(" ", "") == head.group(1)):
                scope = mod.scopes_at(n.lineno)  # the closure and the functions around it
                kw = {k.arg: k.value for k in n.keywords if k.arg}
                first = (kw.get("url") or kw.get("path") or kw.get("endpoint")
                         or (n.args[1] if h.family == "databricks" and len(n.args) > 1 else n.args[0] if n.args else None))
                if first is None:
                    continue
                value = mod.values(first, scope, limit=1)[0]
                break
        if value and value != "{" + h.target.strip() + "}":
            h = RestHit(h.kind, family_of(value), h.method, value[:160], h.file, h.line, h.text, via=h.via)
        out.append(h)
    return out


def resolve_wrappers(root: Path, hits: list[RestHit], graph: Graph, rounds: int = 4) -> list[RestHit]:
    """REST calls made through wrapper functions. A function is a wrapper when the method or URL of an
    HTTP call inside it comes from its own parameters (directly, or through a local variable built from
    them). Each call to a wrapper is then a REST call, with its arguments resolved through local
    assignments and module constants; a caller that passes its own parameters on is a wrapper too."""
    texts: dict[str, list[str]] = {}

    def lines(f: str) -> list[str]:
        if f not in texts:
            try:
                texts[f] = (root / f).read_text(errors="replace").splitlines()
            except OSError:
                texts[f] = []
        return texts[f]

    def row(m) -> tuple[str, str, str, int, int]:
        return (m.id, m.name, graph.signature(m.id), m.start, m.end)

    def node_at(f: str, line: int) -> tuple[str, str, str, int, int] | None:
        m = graph.enclosing(f, line)
        return row(m) if m else None

    def uses(expr: str, body: list[str], at: int, params: list[str]) -> str | None:
        """The parameter an argument comes from, if any."""
        expr = expr.split("=", 1)[1].strip() if re.match(r"\w+\s*=[^=]", expr) else expr.strip()
        names = set(re.findall(r"\b\w+\b", expr))
        if re.fullmatch(r"\w+", expr):
            for ln in reversed(body[:at]):
                m = re.match(rf"\s*{re.escape(expr)}\s*(?::[^=]+)?=\s*(.+)$", ln)
                if m:
                    names |= set(re.findall(r"\b\w+\b", m.group(1)))
                    break
        return next((p for p in params if p in names), None)

    def enclosing_all(f: str, line: int) -> list[tuple[str, str, str, int, int]]:
        return [row(m) for m in graph.enclosing_all(f, line)]

    # wrapper name -> (method parameter or "", path parameter, the parameter order)
    wrappers: dict[str, tuple[str, str, list[str]]] = {}
    fixed: dict[str, str] = {}  # a wrapper's own method, when it has no method parameter
    host_family: dict[str, str] = {}  # a wrapper whose URL names a host: its API family
    for h in hits:
        if h.kind != "call" or h.via:
            continue
        m = re.match(r"\s*(?:[\w.$]*\.)?\w+\s*\((.*)", h.text, re.S)
        args = split_args(m.group(1)) if m else []
        method_arg = next(
            (a for a in args if re.match(r"method\s*=", a)), args[0] if h.method == "REQUEST" and args else ""
        )
        for n in enclosing_all(h.file, h.line):  # narrowest first: a closure's URL can come from the outer function
            params = [q for q in param_names(n[2]) if PATH_PARAM.fullmatch(q) or METHOD_PARAM.fullmatch(q)]
            body = lines(h.file)[n[3] - 1 : n[4]]
            at = h.line - n[3]
            path_p = uses(h.target, body, at, [q for q in params if PATH_PARAM.fullmatch(q)]) if h.target else None
            if path_p:
                method_p = (
                    uses(method_arg, body, at, [q for q in params if METHOD_PARAM.fullmatch(q)]) if method_arg else None
                )
                wrappers.setdefault(n[1], (method_p or "", path_p, param_names(n[2])))
                if not method_p and h.method in {v.upper() for v in HTTP_VERBS}:
                    fixed.setdefault(n[1], h.method)
                if h.family not in ("http", "databricks"):  # its own URL names a host: callers get its family
                    host_family.setdefault(n[1], h.family)
                break
    out: list[RestHit] = []
    done: set[str] = set()
    mods: dict[str, Module] = {}

    def module(f: str) -> Module:
        if f not in mods:
            mods[f] = Module.parse("\n".join(lines(f)))
        return mods[f]

    def calls_at(f: str, line: int, name: str) -> list[tuple[ast.Call, ast.AST | None]]:
        """The calls of `name` starting on a line, with the function they're in."""
        mod = module(f)
        funcs = [n for n in ast.walk(mod.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        out_ = []
        for n in ast.walk(mod.tree):
            fn = getattr(n, "func", None)
            if isinstance(n, ast.Call) and n.lineno == line and (
                    (isinstance(fn, ast.Name) and fn.id == name) or (isinstance(fn, ast.Attribute) and fn.attr == name)):
                inside = [x for x in funcs if x.lineno <= n.lineno <= (x.end_lineno or x.lineno)]
                out_.append((n, min(inside, key=lambda x: (x.end_lineno or x.lineno) - x.lineno) if inside else None))
        return out_

    for _ in range(rounds):
        todo = [w for w in wrappers if w not in done]
        if not todo:
            break
        for w in todo:
            done.add(w)
            method_p, path_p, order = wrappers[w]
            method_p = method_p or next((q for q in order if METHOD_PARAM.fullmatch(q)), "")
            matches = ast_grep(f"{w}($$$)", "python", root) + ast_grep(f"$O.{w}($$$)", "python", root)
            for mt in matches:
                f, line = mt["file"], _line(mt)
                text = " ".join(mt["text"].split())
                for call, scope in calls_at(f, line, w):
                    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and scope.name == w:
                        continue
                    kw = {k.arg: k.value for k in call.keywords if k.arg}

                    def arg(p: str, kw: dict = kw, call: ast.Call = call, order: list[str] = order) -> ast.AST | None:
                        if not p:
                            return None
                        if p in kw:
                            return kw[p]
                        i = order.index(p) if p in order else -1
                        return call.args[i] if 0 <= i < len(call.args) else None

                    path_node, method_node = arg(path_p), arg(method_p)
                    mod = module(f)
                    target = mod.values(path_node, scope, limit=1)[0] if path_node is not None else ""
                    method = mod.values(method_node, scope, limit=1)[0] if method_node is not None else ""
                    cparams = param_names(ast.unparse(scope.args)) if scope is not None else []
                    passes = next((q for q in cparams if PATH_PARAM.fullmatch(q) and "{" + q + "}" in target), None)
                    if passes and scope.name not in wrappers:  # it passes its own URL on: a wrapper too
                        mp = next((q for q in cparams if METHOD_PARAM.fullmatch(q) and "{" + q + "}" in method), "")
                        wrappers[scope.name] = (mp, passes, cparams)
                        if not mp and w in fixed:
                            fixed[scope.name] = fixed[w]
                        if w in host_family:
                            host_family.setdefault(scope.name, host_family[w])
                        continue
                    method = method.upper() if method and "{" not in method else ""
                    fam = family_of(target)
                    if fam in ("http", "databricks") and w in host_family:
                        fam = host_family[w]
                    out.append(RestHit("call", fam, method or fixed.get(w, "?"), target[:160], f, line, text[:200], via=w))
    return out


def enclosing(graph: Graph, file: str, line: int) -> tuple[str, str]:
    """(node id, qualified name) of the narrowest function or method around a line, else the file node."""
    m = graph.enclosing(file, line)
    if m:
        return m.id, m.qname
    return graph.file_node(file) or "", f"{file} (module level)"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def build(name: str, ref: str | None, fetch: bool) -> Path:
    cfg = repo_config(name)
    src = Path(cfg["path"]).expanduser()
    ref = ref or cfg.get("ref", "origin/main")
    if not shutil.which("ast-grep"):
        sys.exit("no ast-grep on PATH: brew install ast-grep")
    if fetch:
        remote, _, branch = ref.partition("/")
        git(src, "fetch", "-q", remote, branch)
    work = CACHE / "worktrees" / name
    commit, live = cgb.build(src, work, ref, cfg["paths"])
    snap = CACHE / name / commit[:12]
    graph_db = cgb.snapshot(live, snap)
    graph = Graph(graph_db)
    hits = join_router_prefixes(work, evaluate_targets(work, scan_rest(work)))
    hits += resolve_wrappers(work, hits, graph)
    files = [r[0] for r in graph.con.execute("SELECT DISTINCT file_path FROM nodes")]
    write_map(snap, name, ref, commit, git(work, "log", "-1", "--format=%cI"), cfg["versions"], files, hits, graph)
    sql_files = [str(p.relative_to(work)) for p in work.rglob("*.sql") if ".git" not in p.parts]
    data = faces.scan_faces(work, src, commit, sorted(set(files) | set(sql_files)))
    with sqlite3.connect(snap / "map.db") as db:
        faces.write_faces(db, data)
    counts = ", ".join(f"{len(v)} {k}" for k, v in data.items())
    print(f"{name} at {commit[:12]} ({ref}): {len(files)} files, {len(hits)} REST sites, {counts} -> {snap}")
    return snap


def write_map(
    snap: Path,
    name: str,
    ref: str,
    commit: str,
    committed: str,
    versions: list[dict],
    files: list[str],
    hits: list[RestHit],
    graph: Graph,
) -> None:
    db = sqlite3.connect(snap / "map.db")
    db.executescript(
        "DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS file_versions; DROP TABLE IF EXISTS rest;"
        "CREATE TABLE meta (repo TEXT, ref TEXT, commit_sha TEXT, committed TEXT, versions TEXT, scanner TEXT);"
        "CREATE TABLE file_versions (file_path TEXT PRIMARY KEY, version TEXT);"
        "CREATE TABLE rest (id INTEGER PRIMARY KEY, kind TEXT, family TEXT, method TEXT, target TEXT, file TEXT,"
        " line INTEGER, text TEXT, version TEXT, node_id TEXT, function TEXT, via TEXT);"
    )
    db.execute("INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?)",
               (name, ref, commit, committed, json.dumps(versions), scanner_version()))
    all_files = sorted(set(files) | {h.file for h in hits})
    db.executemany("INSERT INTO file_versions VALUES (?, ?)", [(f, version_of(f, versions)) for f in all_files])
    rows = []
    for h in hits:
        node_id, func = enclosing(graph, h.file, h.line)
        rows.append({**asdict(h), "version": version_of(h.file, versions), "node_id": node_id, "function": func})
    db.executemany(
        "INSERT INTO rest (kind, family, method, target, file, line, text, version, node_id, function, via)"
        " VALUES (:kind, :family, :method, :target, :file, :line, :text, :version, :node_id, :function, :via)",
        rows,
    )
    db.commit()


def has_snapshot(name: str, commit: str | None = None) -> bool:
    root = CACHE / name
    snaps = [p for p in root.glob("*") if (p / "map.db").exists()] if root.exists() else []
    return any(p.name.startswith(commit[:12]) or commit.startswith(p.name) for p in snaps) if commit else bool(snaps)


def snapshot(name: str, commit: str | None = None) -> Path:
    """A repo's snapshot: the one whose commit starts with `commit`, else the newest built."""
    root = CACHE / name
    snaps = [p for p in root.glob("*") if (p / "map.db").exists()] if root.exists() else []
    if commit:
        snaps = [p for p in snaps if p.name.startswith(commit[:12]) or commit.startswith(p.name)]
    if not snaps:
        sys.exit(f"no snapshot of {name}{' at ' + commit if commit else ''}: run blackbox.py build {name}, or without "
                 f"a build: blackbox.py who-reads --in <its folder> -- <name or text>")
    return max(snaps, key=lambda p: (p / "map.db").stat().st_mtime)


def fallback_folder(name: str) -> Path | None:
    """The folder to search when a repo has no snapshot: its repos.json path, else known_folder, else the current
    directory's repo when its folder is called `name`."""
    try:
        entry = (load_config().get("repos") or {}).get(name)
    except (OSError, ValueError):
        entry = None
    path = entry if isinstance(entry, str) else (entry or {}).get("path") if isinstance(entry, dict) else None
    if path and Path(path).expanduser().is_dir():
        return Path(path).expanduser()
    known = known_folder(name)   # the reuse skill's repo lists, or name as a folder
    if known:
        return known
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    here = Path(top.stdout.strip()) if top.returncode == 0 else None
    return here if here and here.name == name else None


def without_snapshot(repo: str, needle: str, commit: str | None) -> int | None:
    """When the repo has no snapshot (never built, or no CodeGraph), who-reads over its folder instead: every site
    that names `needle`, with its function, but no call chains. None when there is a snapshot to use."""
    if has_snapshot(repo, commit):
        return None
    folder = fallback_folder(repo)
    if not folder:
        return snapshot(repo, commit) and 0   # exits with the message naming both routes
    print(f"no snapshot of {repo}: falling back to who-reads over {folder} (no call chains; "
          f"blackbox.py build {repo} for them)\n", file=sys.stderr)
    return who_reads.main(needle, [folder])


def open_snapshot(snap: Path) -> sqlite3.Connection:
    db = sqlite3.connect(snap / "map.db")
    db.execute(f"ATTACH DATABASE '{snap / 'codegraph.db'}' AS g")
    return db


def rest_rows(
    db: sqlite3.Connection, family: str | None, version: str | None, kind: str | None, match: str | None = None
) -> list[dict]:
    q = "SELECT kind, family, method, target, version, function, file, line, node_id, via FROM rest WHERE 1=1"
    args: list[str] = []
    for col, val in (("family", family), ("version", version), ("kind", kind)):
        if val:
            q += f" AND {col} = ?"
            args.append(val)
    if match:
        q += " AND (family LIKE ? OR method LIKE ? OR target LIKE ? OR text LIKE ?)"
        args += [f"%{match}%"] * 4
    cols = ["kind", "family", "method", "target", "version", "function", "file", "line", "node_id", "via"]
    return [dict(zip(cols, r, strict=True)) for r in db.execute(q + " ORDER BY family, version, file, line", args)]


def file_versions(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT file_path, version FROM file_versions"))


MODULE_LEVEL = ("file", "variable")   # CodeGraph's caller for a call outside any function: the file, or the
                                      # module-level variable the call assigns (src = sql(...))


def link_label(link: Link, versions: dict[str, str], at: str = "") -> str:
    """One step of a chain: a function by its name, a call outside any function as "module level of <file>"; then
    `at` (where it makes the call) and the file's version when it has one. `~` marks a caller found by inference."""
    m = link.method
    who = f"module level of {m.path}" if m.kind in MODULE_LEVEL else m.qname
    v = versions.get(m.path, "")
    return f"{'~' if link.inferred else ''}{who}{at}{f' [{v}]' if v else ''}"


def chain_text(chain: list[Link], versions: dict[str, str]) -> str:
    """A caller chain as "a [v1]  <-  ~b [v1]"."""
    return "  <-  ".join(link_label(link, versions) for link in chain)


def callers_lines(graph: Graph, m, depth: int, versions: dict[str, str]) -> list[str]:
    """`callers` for one function: its place, then each caller chain with the lines of the calls into it. The calls
    one file makes outside any function are one line (`module level of f.py: lines 60 (src = ...), 67`)."""
    calls: dict[str, list[int]] = defaultdict(list)
    for src, line in graph.callers_of.get(m.id, []):
        if line:
            calls[src].append(line)
    out, module = [f"{m.qname}  {m.path}:{m.start}"], defaultdict(list)
    for chain in graph.caller_chains(m.id, depth):
        if len(chain) < 2:
            out.append("  (no callers)")
            continue
        first = chain[1].method
        if first.kind in MODULE_LEVEL and len(chain) == 2:
            module[first.path] += [f"{n} ({first.name} = ...)" if first.kind == "variable" else str(n)
                                   for n in calls.get(first.id, [first.start])]
            continue
        lines = sorted(set(calls.get(first.id, [])))
        at = f" (line{'s' if len(lines) > 1 else ''} {', '.join(map(str, lines))})" if lines else ""
        head = link_label(chain[1], versions, at)   # the call's line sits with the caller that makes it
        out.append("  " + "  <-  ".join([head] + [link_label(x, versions) for x in chain[2:]]))
    for path, sites in module.items():
        sites = sorted(set(sites), key=lambda x: int(x.split()[0]))
        v = versions.get(path, "")
        out.append(f"  module level of {path}{f' [{v}]' if v else ''}: line{'s' if len(sites) > 1 else ''} "
                   + ", ".join(sites))
    return out



def _mid(name: str) -> str:
    return re.sub(r"\W", "_", name)


def _md_table(rows: list[dict], limit: int = 60) -> str:
    if not rows:
        return "(none found)\n"
    cols = list(rows[0])
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows[:limit]:
        out.append("| " + " | ".join(str(r.get(c, "") if r.get(c) is not None else "").replace("|", "\\|")[:120]
                                    for c in cols) + " |")
    if len(rows) > limit:
        out.append(f"\n{len(rows) - limit} more not shown.")
    return "\n".join(out) + "\n"


def load_evidence(cfg: dict) -> list[dict]:
    """The rows of a repo's evidence files (repos.json `evidence`: JSONL paths), when it has any."""
    rows = []
    for f in cfg.get("evidence") or []:
        path = Path(f).expanduser()
        if path.exists():
            rows += [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
        else:
            print(f"evidence file {path} not found: skipped", file=sys.stderr)
    return rows


def load_systems(spec: str) -> list:
    cfg = load_config()
    groups = cfg.get("systems") or {}
    out = []
    for name in spec.split("+"):
        repos = groups.get(name, [name])
        out.append(discover.load_system(
            name, [(r, snapshot(r), repo_config(r, cfg).get("boxes")) for r in repos],
            {r: load_evidence(repo_config(r, cfg)) for r in repos}, {r: CACHE / "worktrees" / r for r in repos}))
    return out


def system_links_for(spec: str) -> list[dict]:
    return discover.system_links(load_systems(spec))


def show_systems(spec: str, zoom: str | None) -> str:
    """Several systems (repos, or the named groups in repos.json `systems`) and how they interact."""
    systems = load_systems(spec)
    links = discover.system_links(systems)
    lines = [f"# {' + '.join(s.name for s in systems)}" + (f" / {zoom}" if zoom else ""), "",
             "Systems are the repos named (or their groups in repos.json `systems`). Links are found in the code: a REST"
             " call matched to a route the other system serves (paths compared from their end), a table one writes and"
             " the other reads, a Python import of a package the other system defines (sys.path or installed), a script"
             " one runs, deploys, reads or names by path that the other has, and API families both call (an overlap, not"
             " a call between them).", ""]
    if not zoom:
        lines += ["```mermaid", "flowchart LR"]
        for sy in systems:
            fams = ", ".join(f for f, _ in sy.families.most_common(3))
            lines.append(f'    {_mid(sy.name)}["{sy.name}<br/>{len(sy.repos)} repos, {len(sy.boxes)} boxes<br/>calls {fams}"]')
        agg = Counter((x["from"], x["to"], x["kind"]) for x in links)
        for (a_, z, k), n in sorted(agg.items()):
            style = "-.->" if k == "both call" else "-->"
            lines.append(f'    {_mid(a_)} {style}|"{n} {k}"| {_mid(z)}')
        lines += ["```", ""]
    else:
        sy = next((x for x in systems if x.name == zoom), None)
        if sy is None:
            sys.exit(f"no system {zoom!r} in {spec}")
        mine = [x for x in links if (x["from"] == zoom or x["to"] == zoom) and x["kind"] != "both call"]
        lines += ["```mermaid", "flowchart LR", f'    subgraph {_mid(zoom)}["{zoom}"]']
        talking = {x["from box"] for x in mine if x["from"] == zoom} | {x["to box"] for x in mine if x["to"] == zoom}
        for b in sy.boxes:
            if b.name in talking or len(b.units) > 2:
                lines.append(f'        {_mid(zoom + b.name)}["{b.name}<br/>{len(b.units)} units"]')
        for x in mine:
            for side in ("from", "to"):
                if x[side] == zoom and x[side + " box"] not in {b.name for b in sy.boxes}:
                    lines.append(f'        {_mid(zoom + x[side + " box"])}["{x[side + " box"]}"]')
        lines.append("    end")
        others = sorted({(x["to"] if x["from"] == zoom else x["from"], x["to box"] if x["from"] == zoom else x["from box"]) for x in mine})
        for o, ob in others:
            lines.append(f'    {_mid(o + ob)}(["{o}: {ob}"])')
        agg = Counter((x["from"] + x["from box"], x["to"] + x["to box"], x["kind"]) for x in mine)
        for (a_, z, k), n in sorted(agg.items()):
            lines.append(f'    {_mid(a_)} -->|"{n} {k}"| {_mid(z)}')
        lines += ["```", ""]
        links = mine
    lines += ["## Links", ""]
    lines.append(_md_table([{k: x[k] for k in ("from", "from box", "to", "to box", "kind", "evidence")} for x in links], 300))
    return "\n".join(lines)


def seams_section(work: Path, commit: str) -> str:
    """The seams skill's view of the build's checkout (where code belongs), when it's at this snapshot's commit."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
        import seams
    except ImportError:
        return ""
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    if head.returncode != 0 or not commit.startswith(head.stdout.strip()[:12]):
        return (f"## Where code belongs (seams)\n\nThe build's checkout is at {head.stdout.strip()[:12] or 'nothing'}, "
                f"not this snapshot's {commit[:12]}: run `seams.py` on a checkout of it.\n")
    return seams.summary(work)


def show(name: str, box: str | None, unit: str | None, commit: str | None) -> str:
    """Markdown: the repo's boxes and their links, or one box (or one unit) with its seven faces."""
    snap = snapshot(name, commit)
    units, db = discover.load_units(snap, load_evidence(repo_config(name)), CACHE / "worktrees" / name)
    boxes = discover.discover(units, repo_config(name).get("boxes"))
    links = discover.box_links(boxes)
    meta = db.execute("SELECT ref, commit_sha, committed FROM meta").fetchone()
    head = f"# {name}" + (f" / {box}" if box else "") + (f" / {unit}" if unit else "")
    lines = [head, "", f"Snapshot {meta[1][:12]} ({meta[0]}, committed {meta[2][:10]}). Boxes are discovered;"
             " `how placed` says from what (rest: the APIs it calls; tables: the tables it shares; hub: split"
             " evidence; name: no evidence, grouped by name; override: repos.json).", ""]
    if not box and not unit:
        lines += ["```mermaid", "flowchart LR"]
        for b in boxes:
            fams = Counter()
            for u in b.units:
                fams.update(u.families)
            label = f"{b.name}<br/>{len(b.units)} units" + (f"<br/>calls {', '.join(f for f, _ in fams.most_common(2))}"
                                                            if fams else "")
            lines.append(f'    {_mid(b.name)}["{label}"]')
        for a, z, kind, what in links:
            lab = f"{len(what)} tables" if kind == "table" else "runs"
            lines.append(f'    {_mid(a)} -->|"{lab}"| {_mid(z)}')
        lines += ["```", "", "## Boxes", ""]
        lines.append(_md_table([{"box": b.name, "units": len(b.units), "how placed": ", ".join(f"{k} {v}" for k, v in b.how.items()),
                                 "members": ", ".join(u.id for u in b.units[:6]) + (" ..." if len(b.units) > 6 else "")}
                                for b in boxes], 200))
        lines += ["## Links", ""]
        lines.append(_md_table([{"from": a, "to": z, "kind": k, "what": ", ".join(w[:5]) + (" ..." if len(w) > 5 else "")}
                                for a, z, k, w in links], 200))
        lines += ["", seams_section(CACHE / "worktrees" / name, meta[1])]
        return "\n".join(lines)
    if unit:
        chosen = [u for u in units if u.id == unit]
        if not chosen:
            sys.exit(f"no unit {unit!r}: see `blackbox.py show {name}`")
    else:
        level, found = boxes, None
        for part in box.split("/"):
            found = next((b for b in level if b.name == part), None)
            if found is None:
                sys.exit(f"no box {part!r} here; boxes: {', '.join(b.name for b in level)}")
            level = discover.children(found)
        chosen = found.units
        kids = discover.children(found)
        if kids:  # the box's own boxes, one level down, and how they link
            lines += ["## Inside", "", "```mermaid", "flowchart LR"]
            for k in kids:
                lines.append(f'    {_mid(k.name)}["{k.name}<br/>{len(k.units)} units"]')
            for a_, z, kind, what in discover.box_links(kids):
                lines.append(f'    {_mid(a_)} -->|"{len(what)} {"tables" if kind == "table" else "runs"}"| {_mid(z)}')
            lines += ["```", ""]
            lines.append(_md_table([{"box": f"{box}/{k.name}", "units": len(k.units),
                                     "how placed": ", ".join(f"{h} {n}" for h, n in k.how.items()),
                                     "members": ", ".join(u.id for u in k.units)} for k in kids]))
            lines += ["## Units", ""]
    ids = {u.id for u in chosen}
    lines += ["```mermaid", "flowchart LR"]
    writers = defaultdict(set)
    for u in chosen:
        lines.append(f'    {_mid(u.id)}["{u.id}<br/>{u.kind}, {u.how}"]')
        for t in u.writes:
            writers[t].add(u.id)
    outside: dict[str, set[str]] = defaultdict(set)
    for u in units:
        if u.id in ids:
            continue
        for t in u.writes:
            outside[t].add(u.box)
    seen_edges = set()
    for u in chosen:
        for t in sorted(u.reads):
            for w in sorted(writers.get(t, ())):
                if (w, u.id) not in seen_edges and w != u.id:
                    seen_edges.add((w, u.id))
                    lines.append(f"    {_mid(w)} --> {_mid(u.id)}")
            for ob in sorted(outside.get(t, ())):
                key = ("box:" + ob, u.id)
                if key not in seen_edges:
                    seen_edges.add(key)
                    lines.append(f'    box_{_mid(ob)}(["{ob}"]) -.-> {_mid(u.id)}')
        for j in sorted(u.runs_jobs):
            if j in ids:
                lines.append(f'    {_mid(u.id)} ==>|"runs"| {_mid(j)}')
    lines += ["```", ""]
    f = discover.faces(db, chosen, units)
    for title in ("inputs", "outputs", "external calls", "serves", "controls", "limits", "schedules", "graph"):
        lines += [f"## {title.capitalize()}", "", _md_table(f[title])]
    return "\n".join(lines)


def snapshot_scanner(snap: Path) -> str:
    try:
        row = sqlite3.connect(snap / "map.db").execute("SELECT scanner FROM meta").fetchone()
    except sqlite3.OperationalError:
        return ""
    return row[0] if row else ""


def snapshots_in_order(name: str, current_only: bool = False) -> list[tuple[str, str, Path]]:
    """(committed ISO time, commit, snapshot dir) of every built snapshot, oldest first; with current_only,
    only those built by this scanner version."""
    out, now = [], scanner_version()
    for p in (CACHE / name).glob("*/map.db"):
        m = sqlite3.connect(p).execute("SELECT committed, commit_sha FROM meta").fetchone()
        if m and (not current_only or snapshot_scanner(p.parent) == now):
            out.append((m[0], m[1], p.parent))
    return sorted(out, key=lambda x: timeline.utc(x[0]))  # by time, not text: commits carry different offsets


def stale_note(name: str) -> str:
    stale = len(snapshots_in_order(name)) - len(snapshots_in_order(name, current_only=True))
    return (f"{stale} snapshot(s) of {name} were built by another scanner version and are left out: rebuild them"
            f" with `blackbox.py history {name} --since <date>`." if stale else "")


def commit_line(src: Path, sha: str) -> str:
    return git(src, "log", "-1", "--format=%cs %h %an: %s", sha)


def history(name: str, since: str, until: str, every: str, most: int) -> None:
    """Build a snapshot per day (or per commit) on the ref, for commits touching the repo's mapped paths."""
    cfg = repo_config(name)
    src, ref = Path(cfg["path"]).expanduser(), cfg.get("ref", "origin/main")
    cs = timeline.commits(src, ref, cfg["paths"], since, until)
    picked = (timeline.daily(cs) if every == "day" else cs)[-most:]
    built = {c for _t, c, _p in snapshots_in_order(name, current_only=True)}  # another scanner's: rebuilt
    todo = [c for c in picked if c[0] not in built]
    print(f"{len(cs)} commits touch {name}'s mapped paths; {len(picked)} picked ({every}); {len(todo)} to build")
    for sha, when_, _author, subject in todo:
        print(f"  {when_[:10]} {sha[:12]} {subject[:70]}")
        build(name, sha, False)
    if todo:  # leave the worktree at the ref's head
        build(name, ref, False)


def changes(name: str, since: str, limit: int) -> str:
    """Markdown: for each built snapshot after the first, what changed since the one before."""
    src = Path(repo_config(name)["path"]).expanduser()
    snaps = [s for s in snapshots_in_order(name, current_only=True) if not since or s[0] >= since]
    lines = [f"# {name}: changes across {len(snaps)} snapshots", ""] + ([stale_note(name), ""] if stale_note(name) else [])
    prev = None
    for when_, sha, path in snaps:
        cur = timeline.facts(path / "map.db")
        if prev is not None:
            d = timeline.diff(prev[1], cur)
            lines += [f"## {commit_line(src, sha)}", "", f"Since {prev[0][:10]} {prev[2][:12]}: {len(d)} changes.", ""]
            for kind, sel, old, new in d[:limit]:
                lines.append(f"- {kind} `{sel}`" + (f": {old[:80]} -> {new[:80]}" if kind == "changed" else
                                                    f": {(new or old)[:100]}"))
            if len(d) > limit:
                lines.append(f"- ... {len(d) - limit} more")
            lines.append("")
        prev = (when_, cur, sha)
    return "\n".join(lines)


def when(name: str, query: str) -> str:
    """Markdown: for each fact the query names, the commit where its value last changed, found by bisecting
    the commits between the two built snapshots it changed between (building snapshots as it goes)."""
    cfg = repo_config(name)
    src, ref = Path(cfg["path"]).expanduser(), cfg.get("ref", "origin/main")
    snaps = snapshots_in_order(name, current_only=True)
    if len(snaps) < 2:
        return f"only {len(snaps)} snapshot of {name}: run `blackbox.py history {name} --since <date>` first"
    states = [(t, c, timeline.facts(p / "map.db")) for t, c, p in snaps]
    sels = timeline.select({k: v for _t, _c, f in states for k, v in f.items()}, query)
    if not sels:
        return f"no fact in {name}'s snapshots matches {query!r}"
    lines = [f"# {name}: when did {query} change", ""] + ([stale_note(name), ""] if stale_note(name) else [])
    cache: dict[str, dict[str, str]] = {c: f for _t, c, f in states}

    def facts_at(sha: str) -> dict[str, str]:
        if sha not in cache:
            snap = CACHE / name / sha[:12]
            if not (snap / "map.db").exists() or snapshot_scanner(snap) != scanner_version():
                build(name, sha, False)
            cache[sha] = timeline.facts(snap / "map.db")
        return cache[sha]

    rebuilt = False
    for sel in sels[:6]:
        vals = [f.get(sel, "") for _t, _c, f in states]
        change = next((i for i in range(len(vals) - 1, 0, -1) if vals[i] != vals[i - 1]), None)
        if change is None:
            lines += [f"- `{sel}`: the same in every snapshot ({states[0][0][:10]} to {states[-1][0][:10]}):"
                      f" {vals[-1][:100] or 'absent'}", ""]
            continue
        a, b = states[change - 1][1], states[change][1]
        between = [c[0] for c in timeline.commits(src, f"{a}..{b}", cfg["paths"])]
        items = [a, *between] if between and between[-1] == b else [a, *between, b]
        i = timeline.bisect(items, lambda sha, s=sel: facts_at(sha).get(s, ""), vals[change - 1])
        rebuilt = rebuilt or len(between) > 1
        old, new = vals[change - 1], facts_at(items[i]).get(sel, "")
        lines += [f"## `{sel}`", "", f"Changed in {commit_line(src, items[i])}.", "",
                  f"- Before: {old[:200] or 'absent'}", f"- After: {new[:200] or 'absent'}",
                  f"- Narrowed from the snapshots of {states[change - 1][0][:10]} and {states[change][0][:10]}"
                  f" ({len(items) - 2} commits between them).", ""]
    if rebuilt:
        build(name, ref, False)  # leave the worktree at the ref's head
    return "\n".join(lines)


def print_table(rows: list[dict], cols: list[str]) -> None:
    print("| " + " | ".join(cols) + " |")
    print("|" + "---|" * len(cols))
    for r in rows:
        print("| " + " | ".join(str(r.get(c, "")).replace("|", "\\|") for c in cols) + " |")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--install", action="store_true", help="install the pinned CodeGraph")
    sub = ap.add_subparsers(dest="cmd")
    b = sub.add_parser("build")
    b.add_argument("repo")
    b.add_argument("--ref")
    b.add_argument("--fetch", action="store_true")
    s = sub.add_parser("snapshots")
    s.add_argument("repo")
    r = sub.add_parser("rest")
    r.add_argument("repo")
    r.add_argument("--family")
    r.add_argument("--version")
    r.add_argument("--kind", choices=("call", "serves", "literal"))
    r.add_argument("--commit")
    r.add_argument("--json", action="store_true")
    t = sub.add_parser("trace")
    t.add_argument("repo")
    t.add_argument("match")
    t.add_argument("--depth", type=int, default=6)
    t.add_argument("--commit")
    t.add_argument("--version")
    t.add_argument("--kind", default="call")
    c = sub.add_parser("callers")
    c.add_argument("repo")
    c.add_argument("name")
    c.add_argument("--depth", type=int, default=3)
    c.add_argument("--commit")
    d = sub.add_parser("diff")
    d.add_argument("repo")
    d.add_argument("a")
    d.add_argument("b")
    hi = sub.add_parser("history", help="build snapshots over a range of commits")
    hi.add_argument("repo")
    hi.add_argument("--since", default="")
    hi.add_argument("--until", default="")
    hi.add_argument("--every", choices=("day", "commit"), default="day")
    hi.add_argument("--max", type=int, default=30, help="at most this many snapshots, the newest")
    ch = sub.add_parser("changes", help="what changed between consecutive snapshots")
    ch.add_argument("repo")
    ch.add_argument("--since", default="")
    ch.add_argument("--limit", type=int, default=40, help="changes listed per step")
    ch.add_argument("--out", type=Path)
    wh = sub.add_parser("when", help="the commit where a fact changed (bisects, building snapshots)")
    wh.add_argument("repo")
    wh.add_argument("query", help="a selector (limit:max_fetches, job:<job>) or a name (max_fetches)")
    lk = sub.add_parser("links", help="the links between systems, as JSON (what `show a+b` draws)")
    lk.add_argument("systems")
    wr = sub.add_parser("who-reads", help="every place a file, key or tag is read, written or named (no build)")
    wr.add_argument("needle")
    wr.add_argument("--in", dest="folders", action="append", type=Path, default=[],
                    help="a folder to search (repeatable; default: the repo of the current directory)")
    sh = sub.add_parser("show", help="the repo's discovered boxes, or one box or unit with its seven faces")
    sh.add_argument("repo")
    sh.add_argument("box", nargs="?")
    sh.add_argument("--unit", help="one job (or app:<dir>) instead of a box")
    sh.add_argument("--commit")
    sh.add_argument("--out", type=Path, help="write the Markdown here instead of printing it")
    a = ap.parse_args(argv)
    if a.install:
        print(cgb.install())
        return 0
    if a.cmd == "who-reads":   # no snapshot, no CodeGraph: the working tree as it is now
        return who_reads.main(a.needle, [f.expanduser() for f in a.folders])
    if a.cmd == "build":
        build(a.repo, a.ref, a.fetch)
    elif a.cmd == "snapshots":
        for p in sorted((CACHE / a.repo).glob("*/map.db")):
            m = sqlite3.connect(p).execute("SELECT ref, commit_sha, committed FROM meta").fetchone()
            print(f"{p.parent.name}  {m[2]}  {m[0]}")
    elif a.cmd == "rest":
        rows = rest_rows(open_snapshot(snapshot(a.repo, a.commit)), a.family, a.version, a.kind)
        if a.json:
            print(json.dumps(rows, indent=1))
        else:
            print_table(rows, ["kind", "family", "method", "target", "via", "version", "function", "file", "line"])
    elif a.cmd in ("trace", "callers") and (rc := without_snapshot(
            a.repo, a.match if a.cmd == "trace" else a.name, a.commit)) is not None:
        return rc
    elif a.cmd == "trace":
        snap = snapshot(a.repo, a.commit)
        db, graph = open_snapshot(snap), Graph(snap / "codegraph.db")
        versions = file_versions(db)
        for row in rest_rows(db, None, a.version, a.kind, a.match):
            print(f"\n{row['family']} {row['method']} {row['target']}  [{row['version']}]  {row['file']}:{row['line']}")
            for chain in graph.caller_chains(row["node_id"], a.depth) if row["node_id"] in graph.by_id else []:
                print("  " + chain_text(chain, versions))
    elif a.cmd == "callers":
        snap = snapshot(a.repo, a.commit)
        graph, versions = Graph(snap / "codegraph.db"), file_versions(open_snapshot(snap))
        for m in graph.named(a.name):
            print("\n" + "\n".join(callers_lines(graph, m, a.depth, versions)))
    elif a.cmd == "history":
        history(a.repo, a.since, a.until, a.every, a.max)
    elif a.cmd == "changes":
        text = changes(a.repo, a.since, a.limit)
        if a.out:
            a.out.write_text(text + "\n")
            print(f"wrote {a.out}")
        else:
            print(text)
    elif a.cmd == "when":
        print(when(a.repo, a.query))
    elif a.cmd == "links":
        print(json.dumps(system_links_for(a.systems), indent=1))
    elif a.cmd == "show":
        is_systems = "+" in a.repo or a.repo in (load_config().get("systems") or {})
        text = show_systems(a.repo, a.box) if is_systems else show(a.repo, a.box, a.unit, a.commit)
        if a.out:
            a.out.write_text(text + "\n")
            print(f"wrote {a.out}")
        else:
            print(text)
    elif a.cmd == "diff":

        def keyset(commit: str) -> set[tuple[str, ...]]:
            db = open_snapshot(snapshot(a.repo, commit))
            return {
                (r["kind"], r["family"], r["method"], r["target"], r["version"], r["function"])
                for r in rest_rows(db, None, None, None)
            }

        old, new = keyset(a.a), keyset(a.b)
        for sign, rows in (("+", new - old), ("-", old - new)):
            for k in sorted(rows):
                print(sign, " | ".join(k))
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
