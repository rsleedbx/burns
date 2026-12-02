"""seams: where code belongs. Groups functions by what they touch, and shows the ones that touch more than one group.

    seams.py <file or folder>... [--out <md>] [--min-share 0.34]
    seams.py --plan <file> [--out <md>]      # before the code: lines `name: need, need, ...`

A function touches things: the external commands it spells (cmd:databricks connections), API paths, URL hosts, files
it names (registry.yaml, *.csv), module-level constants it reads, the modules it calls through (wsl., requests.).
Things that keep turning up in the same functions are one concern (a group); a thing nearly every function touches
(json, the logger) is no concern and is left out. Then:

  - a function whose direct touches are in one group belongs to it;
  - a function that touches two or more groups is mixed: a seam to cut (split it, or keep it as the one place that
    composes them, calling into each group);
  - a function that touches nothing goes with the group of what it calls, else of what calls it;
  - a file that holds functions of several groups is several modules; a call from one group into another is a
    dependency, and two groups calling each other is a cycle.

Standard library only. Python by its AST; shell and JS by reuse_index.functions and effects (coarser).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "reuse" / "scripts"))   # the index (reuse)
import reuse_index as ri  # noqa: E402

# modules and names that say nothing about a concern
NEUTRAL_MODULES = {"json", "os", "sys", "re", "time", "datetime", "dt", "pathlib", "typing", "collections", "itertools",
                   "functools", "math", "logging", "argparse", "shlex", "textwrap", "tempfile", "uuid", "hashlib",
                   "dataclasses", "enum", "abc", "io", "string", "random", "copy", "typer", "mock", "unittest", "ast"}
# Platform basics every notebook or app uses, and the vocabulary an app is written in (query and model builders,
# validation, migrations, a web framework's routes and errors, async primitives: anyio is asyncio's outside twin,
# parsers, tracing spans, which are like a logger): reaching them from several files is normal, not a copied job.
# Making a database engine is a connection. A file format's reader is like json: the file is the concern.
PLATFORM_OPS = re.compile(r"^lib:(?:pyspark|dlt|dbutils\.(?:widgets|notebook|library|fs|jobs)|streamlit|pandas|numpy|"
                          r"mlflow\.(?:start_span|trace|update_current_trace|get_current_active_span)$|"
                          r"yaml|toml|tomli|tomllib|dotenv|pydantic|pydantic_settings|alembic|fastapi|starlette|anyio|"
                          r"trio|lxml|bs4|packaging|sqlalchemy(?!\.(?:create_engine|create_async_engine|"
                          r"engine_from_config|sessionmaker|async_sessionmaker)$))(?:\.|$)")
TOGETHER = 0.67   # two things used together in this share of the places either is used: one concern
MESSAGE_CALLS = {"print", "warn", "exit", "debug", "info", "warning", "error", "exception", "critical", "echo", "secho",
                 "fail", "abort"}   # what a message is handed to (print, a logger, warnings.warn, sys.exit, click/typer)


def _messages(node: ast.AST) -> set[int]:
    """ids of the strings that are messages, not paths or commands: an exception's text, an argument to print, a logger
    or sys.exit, an argparse help=, an assert's message. A file or URL a message names isn't touched."""
    out: set[int] = set()

    def strings(n: ast.AST | None) -> None:
        for c in ast.walk(n) if n is not None else ():
            if isinstance(c, ast.Constant) and isinstance(c.value, str):
                out.add(id(c))
    for n in ast.walk(node):
        if isinstance(n, ast.Raise):
            strings(n.exc)
        elif isinstance(n, ast.Assert):
            strings(n.msg)
        elif isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name in MESSAGE_CALLS:
                for a in n.args:
                    strings(a)
            for k in n.keywords:
                if k.arg in ("help", "description", "epilog", "msg", "message"):
                    strings(k.value)
    return out


# a file name ends there (slot-meta.json.gz is one; spark.sql.shuffle, response.json() and import.meta.env are code)
FILE_RE = re.compile(r"[\w.-]+\.(?:ya?ml|csv|jsonl?|md|toml|ini|cfg|sql|ipynb|pw|env)\b"
                     r"(?!\.(?!gz\b|zst\b|bz2\b|xz\b)\w|\()")
NETWORK = re.compile(r"\b(?:requests|httpx|urllib3?|urlopen|http\.client|aiohttp|websocket|Request\(|fetch\(|"
                     r"curl|wget|gh\s+api|gh api|\"gh\")\b")   # code that makes a request: a host it names is reached
LOCAL_HOST = re.compile(r"^(?:localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|\[?::1\]?)$")   # this machine: no concern
# a host has a dot (https://full-url in a prompt, http://wheel in a test client are no hosts), or is this machine
# a shell line that runs Python: `python3 [-I] .../model-sql.py` (that script, mod:model-sql) or `python -m pkg.mod`
# (that package, lib:pkg), so a shell function that hands a job to Python counts as reaching that module
PY_SCRIPT = re.compile(r"\bpython[\d.]*(?:\s+-[A-Za-z]+)*\s+[\"']?(?:[^\s\"';|&]*/)?([\w-]+)\.py\b")
PY_MODULE = re.compile(r"\bpython[\d.]*(?:\s+-[A-Za-z]+)*\s+-m\s+([A-Za-z_]\w*)")
HOST_RE = re.compile(r"https?://((?:[\w-]+\.)+[\w-]+|localhost|\[?::1\]?)")


def _py_touches(node: ast.AST, consts: dict[str, set[str]], local_defs: set[str],
                imported: dict[str, str]) -> tuple[set[str], set[str], set[str]]:
    """(the things a Python function touches, the names of local functions it calls). mod: only for names the file
    imports (a local variable's attribute says nothing about a concern)."""
    touch, calls = set(), set()
    docs = {id(b.value) for b in ast.walk(node) if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and b.body and isinstance(b.body[0], ast.Expr) and isinstance(b.body[0].value, ast.Constant)
            for b in [b.body[0]]}   # a docstring describes; it doesn't touch
    bases = set()   # names used as `name.attr`: named by the attribute below, not again on their own
    messages = _messages(node)
    inline_hosts: set[str] = set()   # hosts written in the code itself (a link, or a request): kept by the caller
    for n in ast.walk(node):
        if id(n) in docs:
            continue
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            base = n.value.id
            if base in imported and base not in NEUTRAL_MODULES:
                touch.add(_op(imported[base], n.attr))
                bases.add(id(n.value))
            elif base in consts:   # a module-level client: w.postgres -> lib:databricks.postgres
                touch |= {_op(t, n.attr) for t in consts[base]}
                bases.add(id(n.value))
        elif isinstance(n, ast.Name) and id(n) in bases:
            continue
        elif isinstance(n, ast.Name) and n.id in imported and n.id not in NEUTRAL_MODULES \
                and n.id.lstrip("_")[:1].isupper():
            touch.add(imported[n.id])   # a class it imports (FevmClient, Request)
        elif isinstance(n, ast.Name) and n.id in consts:
            touch |= consts[n.id]
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in local_defs:
            calls.add(n.func.id)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in imported \
                and imported[n.func.id].startswith("lib:"):
            touch.add(_op(imported[n.func.id], n.func.id))   # from psycopg import connect; connect(...)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) \
                and n.func.value.id in ("self", "cls") and n.func.attr in local_defs:
            calls.add(n.func.attr)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in messages:
            v = n.value
            inline_hosts |= {f"host:{h}" for h in HOST_RE.findall(v) if not LOCAL_HOST.match(h)}
            touch |= {f"file:{m}" for m in FILE_RE.findall(v) if _named_file(m)}
    return touch, calls, inline_hosts


GENERIC_FILES = {"readme.md", "skill.md", "index.md", "changelog.md", "license.md", "contributing.md", "claude.md",
                 "upgrade.sql", "downgrade.sql", "agents.md", "meta.json", "manifest.json", "manifest.yaml",
                 "config.json", "config.yaml", "config.yml",
                 "settings.json", "package.json", "pyproject.toml", "requirements.txt", "output.json", "result.json",
                 "results.json", "data.json", "data.csv", "input.json", "summary.md", "report.md", "schema.json",
                 "cache.json", "state.json", "summary.json", "out.json", "tmp.json", "log.txt"}


def _named_file(name: str) -> bool:
    """A file name that says what it holds (registry.yaml, vms.yaml), not a dotfile, a scratch name (st.json, i.yaml,
    out.csv) or a name every folder has (README.md, SKILL.md, meta.json, config.yaml): the same such name in two files
    is a coincidence, not one concern."""
    stem = name.rsplit(".", 1)[0]
    return not name.startswith(".") and len(stem) >= 4 and name.lower() not in GENERIC_FILES


def _op(token: str, attr: str) -> str:
    """A library by the operation used, so a concern is a job and not a whole library: lib:psycopg + connect ->
    lib:psycopg.connect, lib:databricks + postgres -> lib:databricks.postgres. A module of the scanned code stays
    by its name (mod:x): calls into it are what makes it a shared module. A capitalised name (Column, TransportError,
    SUCCEEDED, WorkspaceClient) is a type, an error, a constant or a client being made, not an operation: the bare
    library stands for it (setup, no job)."""
    return f"{token}.{attr}" if token.startswith("lib:") and not attr.lstrip("_")[:1].isupper() else token


STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}


def _imported(tree: ast.Module, local: set[str]) -> dict[str, str]:
    """The names a file's imports bind -> the token they stand for: mod:<name> for a module of the scanned code (a
    shared module the file calls), lib:<library> for anything else (a library several files call on their own is a
    copy of one job). The standard library is left out: Path or subprocess say nothing (its commands and hosts do)."""
    out: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                top = a.name.split(".")[0]
                if top not in STDLIB:
                    out[(a.asname or a.name).split(".")[0]] = (f"mod:{a.name.split('.')[-1]}" if a.name.split(".")[-1] in local
                                                               else f"lib:{top}")
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] not in STDLIB:
            mod = (n.module or "").split(".")[-1]
            for a in n.names:
                is_local = n.level > 0 or a.name in local or mod in local
                # a name from one of the code's modules stands for that module (from .shared import Run, DbError ->
                # mod:shared), unless it is the module itself (from . import names -> mod:names)
                tok = f"mod:{a.name}" if a.name in local or not mod else f"mod:{mod}"
                out[a.asname or a.name] = tok if is_local else f"lib:{(n.module or a.name).split('.')[0]}"
    return out


MODULE_LEVEL = "(module level)"   # the row of a file's code outside its functions
SETUP_CALLS = {"Typer", "ArgumentParser", "getLogger", "compile", "TypeVar", "spec_from_file_location", "module_from_spec"}


def _consts(tree: ast.Module, imported: dict[str, str]) -> dict[str, set[str]]:
    """Module-level names -> what each stands for: the hosts and files its strings name (the same URL under two names
    in two files is one thing), and the imported library or module its value calls (w = WorkspaceClient() stands for
    the Databricks SDK, so w.statement_execution touches it). A name that holds neither (a flag, a number, a type
    alias, a table of plain values) stands for nothing: it's one file's setting, not a concern. Setup is left out:
    paths built from __file__, a CLI app or parser, a compiled pattern."""
    out: dict[str, set[str]] = {}
    for n in tree.body:
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
        value = getattr(n, "value", None)
        for t in targets:
            if not isinstance(t, ast.Name) or value is None:
                continue
            src = ast.dump(value)
            calls = {c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
                     for c in ast.walk(value) if isinstance(c, ast.Call)}
            if "__file__" in src or calls & SETUP_CALLS:
                continue
            msgs = _messages(value)
            strs = [c.value for c in ast.walk(value) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                    and id(c) not in msgs]
            named = {f"host:{h}" for v in strs for h in HOST_RE.findall(v) if not LOCAL_HOST.match(h)} | \
                {f"file:{m}" for v in strs for m in FILE_RE.findall(v) if _named_file(m)}
            named |= {imported[b] for b in _call_bases(value) if b in imported and b not in NEUTRAL_MODULES}
            if named:
                out[t.id] = named
    return out


def _call_bases(value: ast.AST) -> set[str]:
    """The names a value's calls start from: WorkspaceClient() -> WorkspaceClient, SparkSession.builder.getOrCreate()
    -> SparkSession, requests.Session() -> requests."""
    out = set()
    for c in ast.walk(value):
        if isinstance(c, ast.Call):
            f = c.func
            while isinstance(f, (ast.Attribute, ast.Call)):
                f = f.value if isinstance(f, ast.Attribute) else f.func
            if isinstance(f, ast.Name):
                out.add(f.id)
    return out


# Databricks notebook globals: a file that uses them without defining them runs where they exist
NOTEBOOK_GLOBALS = {"spark": "lib:pyspark", "dbutils": "lib:dbutils"}


def _code_text(stmts: list[ast.stmt], lines: list[str], docs: set[int]) -> str:
    """The source of some statements without docstring lines (docs: their line numbers, the whole file's), for the
    command and API path rules: a command a docstring names is a description, not a call."""
    out = []
    for n in stmts:
        out += [lines[i - 1] for i in range(n.lineno, (n.end_lineno or n.lineno) + 1) if i not in docs]
    return "\n".join(out)


def _doc_lines(tree: ast.Module) -> set[int]:
    """The line numbers of every docstring in a file (module, classes, functions)."""
    out: set[int] = set()
    for b in ast.walk(tree):
        body = getattr(b, "body", None)
        if isinstance(b, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body \
                and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            out |= set(range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1))
    return out


def _module_level(tree: ast.Module, imported: dict[str, str]) -> ast.Module | None:
    """The code a file runs outside its functions and classes, as one module, or None when there is none: imports,
    the docstring, assignments of constants and of clients made from an imported library (w = WorkspaceClient():
    setup, read through their names) and the `if __name__ == "__main__"` guard (it starts a function, which is read
    on its own) are left out."""
    def is_main_guard(n: ast.stmt) -> bool:
        return isinstance(n, ast.If) and "__name__" in ast.dump(n.test) and "__main__" in ast.dump(n.test)

    def is_const(n: ast.stmt) -> bool:
        if not isinstance(n, (ast.Assign, ast.AnnAssign)) or n.value is None:
            return False
        bases = _call_bases(n.value)
        return not bases or bases <= set(imported) and not any(
            isinstance(c, ast.Attribute) and isinstance(c.value, ast.Name) and c.value.id not in imported
            for c in ast.walk(n.value))   # w = WorkspaceClient(), spark = SparkSession.builder.getOrCreate()
    body = [n for k, n in enumerate(tree.body)
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))
            and not (k == 0 and isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
            and not is_main_guard(n) and not is_const(n)]
    return ast.Module(body=body, type_ignores=[]) if body else None


def scan_file(path: Path, rel: str, local: set[str] = frozenset(), text: str | None = None) -> list[dict[str, Any]]:
    """One row per function: id (rel:name), file, name, line, touches (set), calls (local names)."""
    text = path.read_text(errors="replace") if text is None else text
    rows = []
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        imported = _imported(tree, set(local))
        bound = {t.id for n in ast.walk(tree) for t in getattr(n, "targets", [getattr(n, "target", None)])
                 if isinstance(t, ast.Name)} | {a.asname or a.name for n in ast.walk(tree)
                                                if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        imported |= {k: v for k, v in NOTEBOOK_GLOBALS.items() if k not in bound}
        consts = _consts(tree, imported)
        defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        names = {d.name for d in defs}
        lines, docs = text.splitlines(), _doc_lines(tree)
        units: list[tuple[str, int, ast.AST, str]] = [(d.name, d.lineno, d, _code_text([d], lines, docs)) for d in defs]
        top = _module_level(tree, imported)
        if top is not None:   # code outside any function: one row, so its calls and touches count
            units.append((MODULE_LEVEL, top.body[0].lineno, top, _code_text(top.body, lines, docs)))
        for name, line, node, body in units:
            touch, calls, inline = _py_touches(node, consts, names, imported)
            if NETWORK.search(body):   # a host written inline counts where the code makes a request; one held in a
                touch |= inline        # module-level constant (an API base) always counts, through the name
            touch |= {e for e in ri.effects(body) if e.startswith("cmd:")}
            touch = {_coarse(t) for t in touch}
            ops = {t.split(".", 1)[0] for t in touch if t.startswith("lib:") and "." in t}
            touch -= ops   # lib:databricks beside lib:databricks.postgres is the client being made: setup, not a job
            touch = {t for t in touch if not PLATFORM_OPS.match(t)}
            rows.append({"id": f"{rel}:{name}", "file": rel, "name": name, "line": line, "touches": touch,
                         "calls": calls - {name}})
        return rows
    fns = ri.functions(text, rel)
    names = {f["name"] for f in fns}
    for f in fns:
        touch = {_coarse(e) for e in ri.effects(f["body"]) if e.startswith("cmd:")}
        touch |= {f"file:{m}" for m in FILE_RE.findall(f["body"]) if _named_file(m)}
        touch |= {f"mod:{m}" for m in PY_SCRIPT.findall(f["body"])} | {f"lib:{m}" for m in PY_MODULE.findall(f["body"])}
        if NETWORK.search(f["body"]):   # a host it requests, not one it prints in a link
            touch |= {f"host:{h}" for h in HOST_RE.findall(f["body"]) if not LOCAL_HOST.match(h)}
        calls = {n for n in names if n != f["name"] and re.search(rf"\b{re.escape(n)}\b", f["body"])}
        rows.append({"id": f"{rel}:{f['name']}", "file": rel, "name": f["name"], "line": f["line"], "touches": touch,
                     "calls": calls})
    return rows


def _coarse(t: str) -> str:
    """A command by its program (cmd:databricks connections list -> cmd:databricks: one CLI, one concern); an API path
    by its first two parts (/api/2.1/unity-catalog/... -> /api/2.1, /api/deployments)."""
    if t.startswith("cmd:/"):
        parts = t[4:].split("/")   # ['', 'api', '2.0', 'pipelines', ...]: keep the service after a version
        keep = 4 if len(parts) > 3 and re.fullmatch(r"\d+(\.\d+)?", parts[2]) else 3
        return "api:" + "/".join(parts[:keep])
    if t.startswith("cmd:"):
        return "cmd:" + t[4:].split()[0]
    return t


def _folder_files(folder: Path) -> list[Path]:
    """A folder's files as git sees them (tracked, and untracked ones not ignored), so a virtualenv or node_modules
    inside it isn't read; outside a git checkout, every file but caches and environments."""
    got = subprocess.run(["git", "-C", str(folder), "ls-files", "-co", "--exclude-standard", "-z", "--", "."],
                         capture_output=True, text=True, check=False)
    if got.returncode == 0:
        return [folder / r for r in got.stdout.split("\0") if r and (folder / r).is_file()]
    skip = {"__pycache__", ".venv", "venv", "node_modules", ".git"}
    return [x for x in folder.rglob("*") if x.is_file() and not skip & set(x.parts)]


def scan(paths: list[Path], overrides: dict[Path, str] | None = None) -> list[dict[str, Any]]:
    """Rows of every code file under paths (tests left out); overrides: resolved path -> text to read instead of
    the file (an edit about to be written). Each file's rows are cached by its content."""
    todo = []
    copies: dict[Path, set[str]] = {}
    for p in paths:
        files = [p] if p.is_file() else sorted(x for x in _folder_files(p) if ri.is_code(x) and not ri.is_test(str(x)))
        root = ri.repo_root(p)
        if root is not None:   # a vendored copy is its master's code: the master is where it lives
            vend = copies.setdefault(root, ri.vendored_dests(root))
            files = [x for x in files if str(x.resolve().relative_to(root.resolve())) not in vend]
        todo += [(f, str(f.relative_to(p.parent))) for f in files]
    local = {f.stem for f, _ in todo} | {f.parent.name for f, _ in todo}   # modules and packages of the scanned code
    cache = _load_cache()
    rows, changed = [], False
    for f, rel in todo:
        text = f.read_bytes() if overrides is None or f.resolve() not in overrides else overrides[f.resolve()].encode()
        key = f"{f.resolve()}|{rel}"
        # a file's rows depend on the scanned code's module names only through the ones it imports
        words = re.findall(r"\w+", " ".join(" ".join(m) for m in IMPORT_WORDS.findall(text.decode(errors="replace"))))
        mine = sorted(local & set(words))
        h = (f"{hashlib.sha1(text).hexdigest()[:16]}:{hashlib.sha1(chr(0).join(mine).encode()).hexdigest()[:8]}"
             f":{RULES}")   # the rules too: a row read under older rules is stale
        hit = cache.get(key)
        if hit and hit["h"] == h:
            got = [{**r, "touches": set(r["touches"]), "calls": set(r["calls"])} for r in hit["rows"]]
        else:
            got = scan_file(f, rel, local, text.decode(errors="replace"))
            if overrides is None or f.resolve() not in overrides:   # an edit not yet written isn't cached
                cache[key] = {"h": h, "rows": [{**r, "touches": sorted(r["touches"]), "calls": sorted(r["calls"])}
                                               for r in got]}
                changed = True
        for r in got:
            r["path"] = str(f.resolve())
        rows += got
    if changed:
        _save_cache(cache)
    return rows


RULES = hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:8]   # this file's rules: part of each cache key
IMPORT_WORDS = re.compile(r"(?m)^\s*(?:from\s+\.*([\w.]*)\s+)?import\s+([\w., ()]+)")
CACHE = Path(os.environ.get("SEAMS_CACHE", Path.home() / ".cache" / "seams" / "rows.json"))


_MEM: dict[str, Any] | None = None   # the cache, read once per process
SAVE = True   # False: keep it in memory only (a replay saves once at the end)


def _load_cache() -> dict[str, Any]:
    global _MEM
    if _MEM is None:
        try:
            _MEM = json.loads(CACHE.read_text())
        except (OSError, ValueError):
            _MEM = {}
    return _MEM


def _save_cache(cache: dict[str, Any]) -> None:
    if not SAVE:
        return
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache))
        tmp.replace(CACHE)
    except OSError:
        pass   # no cache: slower next time, same answer


def plan_rows(text: str) -> list[dict[str, Any]]:
    """`name: need, need` lines (# comments, blank lines skipped); a need that is another name is a call."""
    rows = []
    for ln in text.splitlines():
        ln = ln.split("#", 1)[0].strip()
        if ":" not in ln:
            continue
        name, needs = ln.split(":", 1)
        rows.append({"id": f"plan:{name.strip()}", "file": "plan", "name": name.strip(), "line": 0,
                     "touches": {n.strip() for n in needs.split(",") if n.strip()}, "calls": set()})
    names = {r["name"] for r in rows}
    for r in rows:
        r["calls"] = {t for t in r["touches"] if t in names}
        r["touches"] -= r["calls"]
    return rows


def groups(rows: list[dict[str, Any]], min_share: float = 0.34, ubiquitous: float = 0.5) -> dict[str, Any]:
    """Things to groups (union of things that share at least min_share of their functions), then each function's
    place. Returns {groups: {gid: [things]}, place: {id: [gids]}, dropped: [things]}."""
    users: dict[str, set[str]] = defaultdict(set)   # every row that touches a thing, module level included
    fn_users: dict[str, set[str]] = defaultdict(set)   # functions only: they decide which things belong together
    for r in rows:
        for t in r["touches"]:
            users[t].add(r["id"])
            if r["name"] != MODULE_LEVEL:   # a script's top-level code composes everything it does: no vote
                fn_users[t].add(r["id"])
    n = max(len(rows), 1)
    dropped = sorted(t for t, u in users.items() if len(u) / n > ubiquitous and len(rows) >= 8)
    # a thing only one function touches says nothing about where that function belongs among others
    things = sorted(t for t, u in users.items() if t not in dropped and len(u) >= 2)
    parent = {t: t for t in things}

    def find(t: str) -> str:
        while parent[t] != t:
            parent[t] = parent[parent[t]]
            t = parent[t]
        return t
    for i, a in enumerate(things):
        for b in things[i + 1:]:
            inter = len(fn_users[a] & fn_users[b])   # Jaccard: a small thing inside a big one doesn't pull them in
            both = len(users[a] & users[b])   # anywhere, module level included: two things always used together
            if (inter >= 2 and inter / len(fn_users[a] | fn_users[b]) >= min_share) or \
                    (both >= 2 and both / len(users[a] | users[b]) >= TOGETHER):
                parent[find(a)] = find(b)
    members: dict[str, list[str]] = defaultdict(list)
    for t in things:
        members[find(t)].append(t)
    # name each group by its most used thing; number them biggest first
    ordered = sorted(members.values(), key=lambda ts: (-len(set().union(*(users[t] for t in ts))), sorted(ts)))
    gid_of, out = {}, {}
    for k, ts in enumerate(ordered, 1):
        g = f"G{k}"
        out[g] = sorted(ts, key=lambda t: -len(users[t]))
        for t in ts:
            gid_of[t] = g
    place = {r["id"]: sorted({gid_of[t] for t in r["touches"] if t in gid_of}) for r in rows}
    by_name = defaultdict(list)
    for r in rows:
        by_name[(r["file"], r["name"])].append(r["id"])
        by_name[("*", r["name"])].append(r["id"])

    def callee_ids(r: dict[str, Any]) -> list[str]:
        return [i for c in sorted(r["calls"]) for i in (by_name.get((r["file"], c)) or by_name.get(("*", c)) or [])]
    callers: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        for i in callee_ids(r):
            callers[i].append(r["id"])
    for _ in range(3):   # nothing touched: the group of its callees, else of its callers
        for r in rows:
            if place[r["id"]]:
                continue
            got = Counter(g for i in callee_ids(r) for g in place.get(i, [])) or \
                Counter(g for i in callers[r["id"]] for g in place.get(i, []))
            if got:   # ties: the lower group number (bigger group), so every run places it the same way
                place[r["id"]] = [min(got, key=lambda x: (-got[x], int(x[1:])))]
    return {"groups": out, "place": place, "dropped": dropped, "callee_ids": {r["id"]: callee_ids(r) for r in rows}}


def outside(g: dict[str, Any], r: dict[str, Any]) -> list[str]:
    """The groups a row is placed in that hold something outside the scanned code (an API, command, host, file or
    operation). Calling two of the code's own shared modules (mod:...) is composing, and naming a library's types is
    no job: neither is mixing jobs."""
    return [x for x in g["place"][r["id"]] if any(_is_job(t) for t in g["groups"][x])]


def repo_scope(root: Path) -> list[Path]:
    """A checkout's top-level folders and files that hold tracked code: what a nudge compares an edit against."""
    got = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, check=False)
    tops = {r.split("/")[0] for r in got.stdout.split("\0") if r and ri.is_code(Path(r))}
    return sorted(root / t for t in tops if (root / t).exists())


SHARED_NAMES = re.compile(r"(?:^|[/_])(?:shared|common|libs?|util|utils|clients?|core|helpers?|packages?)(?:[/_.]|$)")
MIN_OTHER_FILES = 2   # spread: other files that already reach the thing on their own (set by the replay)


_DECLARED: dict[str, list[tuple[re.Pattern, list[str]]]] = {}


def declared_owners(root: str) -> list[tuple[re.Pattern, list[str]]]:
    """A repo's own word on owners: layers.yaml's owners: map, each concern a match (a regex over a thing) and its
    owners (dotted modules or paths). Read by hand (stdlib): the block's `  name:` keys with `    match: ...` and
    `    owners: [a, b]` lines. [] when the repo has none."""
    if root in _DECLARED:
        return _DECLARED[root]
    out, cur, inside = [], {}, False
    try:
        lines = (Path(root) / "layers.yaml").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines + ["end:"]:
        if line and not line.startswith(" ") and not line.startswith("#"):   # a top-level key
            inside = line.split(":")[0] == "owners"
            continue
        if not inside:
            continue
        m = re.match(r"^  ([\w.-]+):\s*$", line)
        if m or line == "end:":
            cur = {}
        k = re.match(r"^    (match|owners):\s*(.*?)\s*$", line)
        if k:
            cur[k.group(1)] = k.group(2)
            if "match" in cur and "owners" in cur:
                own = [x.strip() for x in cur["owners"].strip("[]").split(",") if x.strip()]
                try:
                    out.append((re.compile(cur["match"]), own))
                except re.error:
                    pass
                cur = {}
    _DECLARED[root] = out
    return out


def _declared(rows: list[dict[str, Any]], things: set[str]) -> str:
    """The file the repo's layers.yaml names as the owner of these things, among the scanned files ('' when none)."""
    r = next((q for q in rows if q.get("path") and q["path"].endswith(q["file"])), None)
    if r is None:
        return ""
    root = r["path"][: -len(r["file"])].rstrip("/")
    files = sorted({q["file"] for q in rows})
    for pat, owners in declared_owners(root):
        if any(pat.search(t) for t in things):
            for o in owners:
                mod = o.replace(".", "/")
                hit = next((f for f in files if f == o or ("/" + f).endswith((f"/{mod}.py", f"/{mod}/__init__.py"))), "")
                if hit:
                    return hit
    return ""


def owner_of(rows: list[dict[str, Any]], things: set[str], files: list[str] | None = None) -> tuple[str, list[str]]:
    """Where a concern (its things) belongs: the owner the repo declares (layers.yaml owners:, when one matches);
    else among files (default: every file reaching it), one in a shared-sounding
    place first (shared, common, lib, util, client, core, helpers), then one with functions that do only this job
    (a helper to call), then the one with the most functions doing it, then the shortest path. Returns (file, up to 3 of its functions that do it)."""
    direct = [q for q in rows if q["touches"] & things]
    named = _declared(rows, things)
    if named:
        mine = [q for q in direct if q["file"] == named and q["name"] != MODULE_LEVEL]
        return named, [q["name"] for q in mine][:3]
    files = files or sorted({q["file"] for q in direct})
    if not files:
        return "", []

    def pure(q: dict[str, Any]) -> bool:   # does only this job: a helper others can call
        return q["name"] != MODULE_LEVEL and not {t for t in q["touches"] if not t.startswith("mod:")} - things
    helpers = Counter(q["file"] for q in direct if pure(q))
    per = Counter(q["file"] for q in direct if q["name"] != MODULE_LEVEL)
    owner = min(files, key=lambda f: (not SHARED_NAMES.search(f), not helpers[f], -helpers[f], -per[f], len(f), f))
    mine = [q for q in direct if q["file"] == owner and q["name"] != MODULE_LEVEL]
    return owner, [q["name"] for q in sorted(mine, key=lambda q: not pure(q))][:3]


def _is_job(t: str) -> bool:
    """Whether a thing is an outside job: an operation, file, API, host or command; not a module of the scanned code,
    not a bare library name (a class it makes, a type it names)."""
    return not t.startswith("mod:") and not (t.startswith("lib:") and "." not in t)


def job_of(r: dict[str, Any]) -> set[str]:
    """A row's outside job: the specific things it touches (_is_job)."""
    return {t for t in r["touches"] if _is_job(t)}


def where(rows: list[dict[str, Any]], rel: str, name: str) -> str:
    """For `find`: where the job of function `name` in `rel` lives, as a short note ('' when it touches nothing
    outside or seams has no row for it): 'owns X' when this file is the owner, else 'X is mostly in F (fns)'."""
    r = next((q for q in rows if q["file"] == rel and q["name"] == name), None)
    things = job_of(r) if r else set()
    if not things:
        return ""
    owner, fns = owner_of(rows, things)
    shown = ", ".join(sorted(things)[:2])
    if owner == rel or not owner:
        return f"seams: owns {shown}"
    return f"seams: {shown} is mostly in {owner}" + (f" ({', '.join(fns)})" if fns else "")


def nudge(paths: list[Path], edited: Path, new_text: str, min_other_files: int = MIN_OTHER_FILES,
          before: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """What an edit (edited's text becoming new_text) does to the structure, for the code under paths:
    - spread: a function it adds or changes reaches something (an API, command, file, library operation) that
      min_other_files or more other files already reach on their own, and this file didn't before.
    Mixed functions are left to the report: in the replay every mixed nudge was one job (psycopg.connect beside
    psycopg.SQL, a bundle file beside the CLI that deploys it).
    Each finding names the other files and the one that holds most of that concern (the place to put it).
    before: the rows without the edit, when the caller has them."""
    key = edited.resolve()
    before = scan(paths) if before is None else before
    after = scan(paths, overrides={key: new_text})
    g = groups(after)
    mine_before = {r["name"]: r for r in before if r.get("path") == str(key)}
    mine_after = [r for r in after if r.get("path") == str(key)]
    if not mine_after:
        return []
    rel = mine_after[0]["file"]
    file_had = set().union(*(r["touches"] for r in mine_before.values())) if mine_before else set()
    gid_of = {t: x for x, ts in g["groups"].items() for t in ts}
    reach: dict[str, set[str]] = defaultdict(set)
    for r in after:
        for t in r["touches"]:
            reach[t].add(r["file"])
    out, seen_groups = [], set()
    for r in mine_after:
        old = mine_before.get(r["name"])
        gained = r["touches"] - (old["touches"] if old else set())
        for t in sorted(gained - file_had):
            x = gid_of.get(t)
            if not _is_job(t) or x is None or x in seen_groups or (t.startswith("cmd:") and " " not in t):
                continue   # a bare library or CLI name (a class it makes, a program it runs) isn't one job
            others = sorted({f for th in g["groups"][x] for f in reach[th]} - {rel})
            if len(others) < min_other_files:
                continue
            seen_groups.add(x)
            owner, fns = owner_of(after, set(g["groups"][x]), others)
            out.append({"kind": "spread", "function": r["name"], "file": rel, "group": x,
                        "things": g["groups"][x][:4], "others": others, "owner": owner, "owner_functions": fns})

    return out


def nudge_text(findings: list[dict[str, Any]]) -> str:
    """The findings as a note to Claude: what the edit did to the structure and the move to make now."""
    lines = []
    for f in findings:
        if f["kind"] == "spread":
            more = f" (+{len(f['others']) - 3} more)" if len(f["others"]) > 3 else ""
            fns = f" ({', '.join(f['owner_functions'])})" if f["owner_functions"] else ""
            lines.append(f"- `{f['function']}` in {f['file']} reaches {', '.join(f['things'])} on its own, like "
                         f"{len(f['others'])} other files ({', '.join(f['others'][:3])}{more}). Most of it is in "
                         f"{f['owner']}{fns}: call that, or move it into one module now and call it from both.")
        else:
            lines.append(f"- `{f['function']}` in {f['file']} does two jobs ({', '.join(f['things'])}): split it, or "
                         f"keep it as the one place that combines them and move each job into its own function.")
    return ("seams: this edit changes where code belongs.\n" + "\n".join(lines) +
            "\nRefactor in this change while it is small, or say why not.") if lines else ""


def spread_of(rows: list[dict[str, Any]], g: dict[str, Any]) -> tuple[list, list]:
    """(concerns spread over files, shared modules): each (group id, its things, Counter of files placed in it).
    A group of only the scanned code's modules (mod:...) called from several files is a shared module, the goal."""
    spread, called = [], []
    for gid, ts in g["groups"].items():
        files = Counter(r["file"] for r in rows if gid in g["place"][r["id"]])
        if len(files) > 1 and all(t.startswith("mod:") for t in ts):
            called.append((gid, ts, files))
        elif len(files) > 1 and any(_is_job(t) for t in ts):
            spread.append((gid, ts, files))
    return spread, called


def _edges(rows: list[dict[str, Any]], g: dict[str, Any]) -> Counter[tuple[str, str]]:
    """Calls between groups that each hold a job (_is_job): (A, B) -> how many calls from A's functions into B's. A
    group of a shared module's callers (mod:x) isn't a boundary: calls both ways between two of them are no cycle."""
    job = {x for x, ts in g["groups"].items() if any(_is_job(t) for t in ts)}
    edges: Counter[tuple[str, str]] = Counter()
    for r in rows:
        for i in g["callee_ids"][r["id"]]:
            for a in g["place"][r["id"]]:
                for b in g["place"].get(i, []):
                    if a != b and a in job and b in job:
                        edges[(a, b)] += 1
    return edges


def counts(rows: list[dict[str, Any]], g: dict[str, Any]) -> dict[str, int]:
    """The structure in four numbers, lower is cleaner: concerns spread over files, mixed functions, scripts reaching
    several concerns at top level, and cycles (two groups calling each other)."""
    spread, _ = spread_of(rows, g)
    edges = _edges(rows, g)
    return {"spread": len(spread),
            "mixed": sum(len(outside(g, r)) > 1 and r["name"] != MODULE_LEVEL for r in rows),
            "scripts": sum(len(outside(g, r)) > 1 and r["name"] == MODULE_LEVEL for r in rows),
            "cycles": sum(1 for a, b in edges if a < b and (b, a) in edges),
            "functions": len(rows)}


def summary(root: Path, n: int = 8) -> str:
    """Markdown for another tool's page (blackbox show): the biggest concerns spread over files, each with the file
    that owns it and the functions there that do it."""
    rows = scan(repo_scope(root))
    g = groups(rows)
    spread, _ = spread_of(rows, g)
    spread.sort(key=lambda x: -len(x[2]))
    lines = ["## Where code belongs (seams)", "",
             (f"Concerns several files reach on their own ({len(spread)}), biggest first, with the file that owns "
              "each: the others should call it. `seams.py <folders>` has the full report."), "",
             "| concern | files | owner |", "|---|---|---|"]
    for _gid, ts, files in spread[:n]:
        owner, fns = owner_of(rows, set(ts))
        fn_note = f" ({', '.join(fns)})" if fns else ""
        lines.append(f"| {', '.join(ts[:3])} | {len(files)} | `{owner}`{fn_note} |")
    return "\n".join(lines) + "\n"


def render(rows: list[dict[str, Any]], g: dict[str, Any], title: str) -> str:
    place, groups_ = g["place"], g["groups"]
    lines = [f"# Seams: {title}", "",
             (f"{len(rows)} functions, {len(groups_)} groups. A group is things that keep turning up together; "
              f"left out as no concern (in more than half the functions): {', '.join(g['dropped']) or 'none'}."), ""]
    spread, called = spread_of(rows, g)
    lines += [f"## Concerns spread over files ({len(spread)}): where copies live", "",
              "A host, command, API or file several files reach on their own: give it one module the others call.", ""]
    for gid, ts, files in sorted(spread, key=lambda x: -sum(x[2].values())):
        lines.append(f"- **{gid}** ({', '.join(ts[:3])}): " + ", ".join(f"`{f}` ({n})" for f, n in files.most_common()))
    lines += ["", f"## Shared modules ({len(called)}): called from several files, as intended", ""]
    for gid, ts, files in sorted(called, key=lambda x: -sum(x[2].values())):
        lines.append(f"- **{gid}** ({', '.join(ts)}): " + ", ".join(f"`{f}` ({n})" for f, n in files.most_common()))
    lines.append("")
    mixed = [r for r in rows if len(outside(g, r)) > 1 and r["name"] != MODULE_LEVEL]
    lines += [f"## Mixed functions ({len(mixed)}): seams to cut", "",
              "Each touches more than one group: split it, or keep it as the one place that composes them.", ""]
    for r in sorted(mixed, key=lambda r: -len(place[r["id"]])):
        lines.append(f"- `{r['id']}` (line {r['line']}): {', '.join(outside(g, r))}  "
                     f"[{', '.join(sorted(r['touches']))[:200]}]")
    scripts = [r for r in rows if len(outside(g, r)) > 1 and r["name"] == MODULE_LEVEL]
    lines += ["", f"## Scripts that reach several concerns at top level ({len(scripts)})", "",
              "Code outside any function that does each job itself: once a concern has a module, call it from here.", ""]
    for r in sorted(scripts, key=lambda r: -len(place[r["id"]])):
        lines.append(f"- `{r['file']}` (from line {r['line']}): {', '.join(outside(g, r))}")
    lines += ["", "## Groups", ""]
    for gid, ts in groups_.items():
        fns = [r for r in rows if place[r["id"]] == [gid]]
        files = Counter(r["file"] for r in fns)
        lines += [f"### {gid}: {', '.join(ts[:4])}{' ...' if len(ts) > 4 else ''}", "",
                  f"Touches: {', '.join(ts)}", "",
                  f"{len(fns)} functions only here, in " + ", ".join(f"{f} ({n})" for f, n in files.most_common()), ""]
        lines += [f"- `{r['id']}`" for r in fns[:40]]
        lines.append("")
    lines += ["## Files holding more than one group", ""]
    per_file: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        for x in place[r["id"]]:
            per_file[r["file"]][x] += 1
    for f, c in sorted(per_file.items()):
        if len(c) > 1:
            lines.append(f"- `{f}`: " + ", ".join(f"{x} ({n})" for x, n in c.most_common()))
    edges = _edges(rows, g)
    lines += ["", "## Calls between groups", "",
              "A -> B: functions of A call functions of B (groups that hold an outside job). Both ways is a cycle.", ""]
    for (a, b), k in sorted(edges.items()):
        cyc = " (cycle)" if (b, a) in edges else ""
        lines.append(f"- {a} -> {b}: {k}{cyc}")
    unplaced = [r["id"] for r in rows if not place[r["id"]]]
    if unplaced:
        lines += ["", f"## Touching nothing, calling nothing placed ({len(unplaced)})", "",
                  ", ".join(f"`{i}`" for i in unplaced[:60])]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="seams.py", description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--plan")
    ap.add_argument("--out")
    ap.add_argument("--min-share", type=float, default=0.34)
    a = ap.parse_args(argv)
    if a.plan:
        rows, title = plan_rows(Path(a.plan).read_text()), f"plan {a.plan}"
    else:
        if not a.paths:
            ap.error("give files or folders, or --plan")
        rows, title = scan([Path(p).resolve() for p in a.paths]), ", ".join(a.paths)
    g = groups(rows, a.min_share)
    md = render(rows, g, title)
    if a.out:
        Path(a.out).expanduser().write_text(md)
        mixed = sum(len(outside(g, r)) > 1 and r["name"] != MODULE_LEVEL for r in rows)
        print(f"{a.out}: {len(rows)} functions, {len(g['groups'])} groups, {mixed} mixed")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
