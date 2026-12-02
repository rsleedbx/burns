"""A snapshot's faces beyond REST calls: schedules (jobs and tasks), inputs and outputs (tables read and
written), controls (parameters, widgets, environment variables, switch tables), and limits.

    from faces import scan_faces, write_faces
    data = scan_faces(work, src_repo, ref, files)   # dict of row lists
    write_faces(map_db, data)                        # tables: jobs, job_targets, tasks, table_uses, controls, limits

A control is documented when a markdown or reStructuredText file in the repo, at the same ref, names it
as a whole word (`git grep`, the full repo, not only the sparse paths). Limits are numeric settings whose
names say they bound something (max, limit, cap, timeout, window, batch, retry, ttl, ...): module-level
constants, job and task parameters, and each job's timeout and concurrency.

Blackbox's own; it uses the shared dab_jobs, table_io and pyvalue modules.
"""

from __future__ import annotations

import ast
import posixpath
import re
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path

import dab_jobs
import pyvalue
import table_io
from pyvalue import Module

LIMIT_NAME = re.compile(
    r"(max|min|limit|cap|timeout|window|batch|retry|retries|attempt|ttl|retention|pace|interval|budget|age|"
    r"threshold|top_?n|page_size|chunk|quota|days|hours|seconds|minutes|chars|bytes|tokens|rows|items|results|"
    r"pages|size|length|_len\b|per_|budget|ttl|expir|lookback|cache)", re.I)
SWITCH_TABLE = re.compile(r"(killswitch|kill_switch|switch|serving_controls|feature_flag|flags|settings|config)", re.I)
NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def scan_jobs(work: Path) -> dict[str, list[dict]]:
    jobs, targets, tasks = [], [], []
    for yml in dab_jobs.find_bundles(work):
        for j in dab_jobs.jobs(dab_jobs.load_bundle(work, yml)):
            jobs.append({"job": j.key, "name": j.name, "bundle": j.bundle, "file": j.file, "schedule": j.when.schedule,
                         "timezone": j.when.timezone, "trigger": j.when.trigger, "trigger_detail": j.when.trigger_detail,
                         "paused": j.when.paused, "timeout_s": j.timeout_s, "max_concurrent_runs": j.max_concurrent_runs,
                         "notify": ", ".join(j.notify_on_failure), "description": j.description[:500],
                         "parameters": ", ".join(f"{k}={v}" for k, v in j.parameters.items())[:1000]})
            for t, w in j.targets.items():
                targets.append({"job": j.key, "bundle": j.bundle, "target": t, "schedule": w.schedule, "trigger": w.trigger,
                                "trigger_detail": w.trigger_detail, "paused": w.paused,
                                "parameters": ", ".join(f"{k}={v}" for k, v in j.target_parameters.get(t, {}).items())})
            for t in j.tasks:
                tasks.append({"job": j.key, "bundle": j.bundle, "task": t.key, "kind": t.kind, "ref": t.ref[:300],
                              "file": t.file, "run_job": t.run_job, "depends_on": ", ".join(t.depends_on),
                              "parameters": ", ".join(f"{k}={v}" for k, v in t.parameters.items())[:1000]})
    return {"jobs": jobs, "job_targets": targets, "tasks": tasks}


def scan_tables(work: Path, files: list[str]) -> list[dict]:
    rows = []
    for rel in files:
        if rel.endswith((".sql", ".py")):
            rows += [asdict(u) for u in table_io.scan_file(work / rel, rel)]
    return rows


def _documented(src: Path, ref: str, names: set[str]) -> set[str]:
    """The names a .md or .rst file at ref mentions as a whole word."""
    names = {n for n in names if n and re.fullmatch(r"[\w.:-]{3,}", n)}
    if not names:
        return set()
    proc = subprocess.run(
        ["git", "-C", str(src), "grep", "-o", "-h", "-w", "-F", "-I", *sum((["-e", n] for n in sorted(names)), []), ref,
         "--", "*.md", "*.rst"], capture_output=True, text=True)
    return {ln.split(":", 2)[-1] for ln in proc.stdout.splitlines()} & names


def _number(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return str(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        n = _number(node.operand)
        return f"-{n}" if n is not None else None
    return None


def python_limits(tree: ast.Module) -> list[tuple[str, str, int, str]]:
    """(name, value, line, source) for numbers named like a limit: module constants, class fields (a plain
    number, or `Field(default=...)` / `field(default=...)`), and function parameter defaults."""
    out = []
    for st in tree.body:
        if isinstance(st, (ast.Assign, ast.AnnAssign)):
            for tg in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                n = _number(st.value)
                if isinstance(tg, ast.Name) and n is not None and LIMIT_NAME.search(tg.id):
                    out.append((tg.id, n, st.lineno, "constant"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for st in node.body:
                if not isinstance(st, (ast.Assign, ast.AnnAssign)):
                    continue
                val = st.value
                if isinstance(val, ast.Call) and ast.unparse(val.func).split(".")[-1] in ("Field", "field"):
                    val = next((k.value for k in val.keywords if k.arg == "default"), val.args[0] if val.args else None)
                n = _number(val)
                for tg in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                    if isinstance(tg, ast.Name) and n is not None and LIMIT_NAME.search(tg.id):
                        out.append((f"{node.name}.{tg.id}", n, st.lineno, "class field"))
        elif isinstance(node, ast.Dict):  # config dictionaries: {"max_result_chars": 150000}
            for k, v in zip(node.keys, node.values, strict=False):
                n = _number(v)
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and n is not None and LIMIT_NAME.search(k.value):
                    out.append((k.value, n, getattr(k, "lineno", 0), "config dict"))
        elif isinstance(node, ast.Call) and node.keywords and ast.unparse(node.func).split(".")[-1][:1].isupper():
            for k in node.keywords:  # Settings(max_tokens=12000): a constructor's limit-like keywords
                n = _number(k.value)
                if k.arg and n is not None and LIMIT_NAME.search(k.arg):
                    out.append((f"{ast.unparse(node.func).split('.')[-1]}({k.arg})", n, node.lineno, "constructor argument"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            pos = a.posonlyargs + a.args
            pairs = list(zip(pos[len(pos) - len(a.defaults):], a.defaults)) + [
                (k, d) for k, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            for arg, d in pairs:
                n = _number(d)
                if n is not None and LIMIT_NAME.search(arg.arg):
                    out.append((f"{node.name}({arg.arg})", n, node.lineno, "parameter default"))
    return out


ROW = re.compile(r"\(([^()]*(?:\([^()]*\)[^()]*)*)\)")


def sql_config_limits(sql: str) -> list[tuple[str, str, int]]:
    """(name, value, line) for config a SQL file seeds: rows keyed by a dotted or snake name with a number
    (`('salience.recency_half_life_days', 30.0, ...)`), and the numeric columns of `VALUES ... AS v(cols)`
    rows named like a limit (`B0.max_items`)."""
    out = []
    for m in re.finditer(r"\bVALUES\b(.*?)\bAS\s+\w+\s*\(([^)]*)\)", sql, re.I | re.S):
        cols = [c.strip() for c in m.group(2).split(",")]
        for row in ROW.finditer(m.group(1)):
            vals = [v.strip() for v in row.group(1).split(",")]
            if len(vals) != len(cols):
                continue
            key = vals[0].strip("'")
            line = sql.count("\n", 0, m.start(1) + row.start()) + 1
            for c, v in zip(cols, vals, strict=True):
                if NUMBER.match(v) and LIMIT_NAME.search(c):
                    out.append((f"{key}.{c}", v, line))
    for m in re.finditer(r"\(\s*'([a-z][\w.]*[._][\w.]*)'\s*,\s*(-?\d+(?:\.\d+)?)\s*[,)]", sql):
        out.append((m.group(1), m.group(2), sql.count("\n", 0, m.start()) + 1))
    return out


def scan_controls_and_limits(work: Path, src: Path, ref: str, files: list[str], jobs: dict[str, list[dict]],
                             tables: list[dict]) -> tuple[list[dict], list[dict]]:
    controls: list[dict] = []
    limits: list[dict] = []

    def control(kind: str, name: str, default: str, file: str, line: int, owner: str) -> None:
        controls.append({"kind": kind, "name": name, "default": default[:200], "file": file, "line": line,
                         "owner": owner, "documented": False})

    def limit(name: str, value: str, file: str, line: int, owner: str, source: str) -> None:
        limits.append({"name": name, "value": value[:120], "file": file, "line": line, "owner": owner, "source": source})

    for j in jobs["jobs"]:
        for kv in filter(None, (j["parameters"] or "").split(", ")):
            k, _, v = kv.partition("=")
            control("job parameter", k, v, j["file"], 0, j["job"])
            if LIMIT_NAME.search(k) and NUMBER.match(v.strip()):
                limit(k, v, j["file"], 0, j["job"], "job parameter")
        if j["timeout_s"]:
            limit("timeout_seconds", str(j["timeout_s"]), j["file"], 0, j["job"], "job")
        if j["max_concurrent_runs"]:
            limit("max_concurrent_runs", str(j["max_concurrent_runs"]), j["file"], 0, j["job"], "job")
    for t in jobs["tasks"]:
        for kv in filter(None, (t["parameters"] or "").split(", ")):
            k, _, v = kv.partition("=")
            control("task parameter", k, v, t["file"] or t["ref"], 0, f"{t['job']}.{t['task']}")
            if LIMIT_NAME.search(k) and NUMBER.match(v.strip()):
                limit(k, v, t["file"] or t["ref"], 0, f"{t['job']}.{t['task']}", "task parameter")
    for rel in files:
        if not rel.endswith(".py"):
            continue
        try:
            text = (work / rel).read_text(errors="replace")
        except OSError:
            continue
        mod = Module.parse(text)
        for k, v in mod.params.items():
            control("notebook parameter", k, v, rel, 0, rel)
            if LIMIT_NAME.search(k) and NUMBER.match(v.strip()):
                limit(k, v, rel, 0, rel, "notebook parameter")
        for k, v in mod.env.items():
            control("environment variable", k, v, rel, 0, rel)
        for name, value, line, source in python_limits(mod.tree):
            limit(name, value, rel, line, rel, source)
    for rel in files:  # config rows a SQL file seeds
        if rel.endswith(".sql"):
            try:
                text = (work / rel).read_text(errors="replace")
            except OSError:
                continue
            for name, value, line in sql_config_limits(text):
                limit(name, value, rel, line, rel, "sql config")
    for u in tables:
        if u["op"] == "read" and SWITCH_TABLE.search(u["key"]):
            control("switch or config table", u["key"], "", u["file"], u["line"], u["file"])
    seen = set()
    controls = [c for c in controls if not ((k := (c["kind"], c["name"], c["owner"])) in seen or seen.add(k))]
    docs = _documented(src, ref, {c["name"].split(".")[-1] for c in controls})
    for c in controls:
        c["documented"] = c["name"].split(".")[-1] in docs
    return controls, limits


def fill_sql_params(tables: list[dict], tasks: list[dict]) -> list[dict]:
    """A table named by a SQL parameter (`{sql:p}`) becomes the table each task running its file passes as p
    (one row per distinct value); one no task fills stays as the placeholder."""
    params: dict[str, dict[str, set[str]]] = {}
    for t in tasks:
        if t["file"]:
            for kv in filter(None, (t["parameters"] or "").split(", ")):
                k, _, v = kv.partition("=")
                params.setdefault(t["file"], {}).setdefault(k.lower(), set()).add(v)
    out = []
    for u in tables:
        m = re.fullmatch(r"\{sql:(\w+)\}", u["key"])
        values = params.get(u["file"], {}).get(m.group(1), set()) if m else set()
        keys = {table_io.table_key(v): v for v in values if table_io.table_key(v)}
        if not keys:
            out.append(u)
        for key, value in sorted(keys.items()):
            out.append({**u, "table": value, "key": key})
    return out


def scan_packages(work: Path) -> list[dict]:
    """The top-level Python packages the repo defines: a folder with __init__.py whose parent has none (what
    `import <name>` finds once its parent folder is on sys.path, whichever way the importer puts it there)."""
    out = []
    for init in sorted(work.rglob("__init__.py")):
        d = init.parent
        if any(p in (".git", "node_modules", ".venv", "__pycache__") for p in d.parts) or (d.parent / "__init__.py").exists():
            continue
        if d.name.isidentifier():
            out.append({"package": d.name, "file": str(init.relative_to(work))})
    return out


def _package_of(work: Path, f: str) -> list[str]:
    """The dotted package a file is in (its folders up while each has __init__.py), as parts; [] outside one."""
    parts, d = [], (work / f).parent
    while (d / "__init__.py").exists() and d != work:
        parts.insert(0, d.name)
        d = d.parent
    return parts


def scan_imports(work: Path, files: list[str]) -> list[dict]:
    """Each Python file's imports: the full module, its top-level name, the names imported, the line. A relative
    import is resolved against the file's package (`from .x import y` in pkg/a.py is pkg.x), marked relative; one
    that climbs out of its package, or a file in no package, is left out."""
    out = []
    for f in files:
        if not f.endswith(".py"):
            continue
        try:
            tree = ast.parse((work / f).read_text(errors="replace"))
        except (SyntaxError, OSError, ValueError):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    out.append({"file": f, "line": n.lineno, "module": a.name, "top": a.name.split(".")[0], "names": "",
                                "relative": 0})
            elif isinstance(n, ast.ImportFrom) and not n.level and n.module:
                out.append({"file": f, "line": n.lineno, "module": n.module, "top": n.module.split(".")[0],
                            "names": ", ".join(a.name for a in n.names), "relative": 0})
            elif isinstance(n, ast.ImportFrom) and n.level:
                pkg = _package_of(work, f)
                base = pkg[:len(pkg) - (n.level - 1)] if n.level - 1 <= len(pkg) else []
                if not base:
                    continue
                mod = ".".join(base + ([n.module] if n.module else []))
                out.append({"file": f, "line": n.lineno, "module": mod, "top": base[0],
                            "names": ", ".join(a.name for a in n.names), "relative": n.level})
    return out


SCRIPT_EXT = (".sh", ".bash", ".py")
# a script run from shell: after bash/sh/source/./python[3]/uv run anywhere on the line, or the path itself in
# command position (the line's start, or after ; & | ( ` $( )
SCRIPT_PATH = r"[\w$.{}~/\\\"'-]*[\w.-]+\.(?:sh|bash|py)\b"
SHELL_RUN = re.compile(r"(?:^|[\s;&|(`])(?:bash|sh|source|\.|python3?|uv\s+run(?:\s+-\S+)*)\s+(?:-\S+\s+)*"
                       rf"(?P<path>{SCRIPT_PATH})")
SHELL_CMD = re.compile(rf"(?:^\s*|[;&|(`]\s*|\$\(\s*)(?P<path>{SCRIPT_PATH})")
# shell commands that deploy or read a script file rather than run it
SHELL_DEPLOY = re.compile(r"\bdatabricks\b[^#\n]*?\b(?:workspace\s+(?:import(?:-dir)?|upload)|fs\s+cp|bundle\s+deploy)\b"
                          rf"[^#\n]*?(?P<path>{SCRIPT_PATH})")
SHELL_READ = re.compile(rf"(?:^|[\s;&|(`])(?:cat|sed|grep|awk|jq|yq|head|tail|diff|wc)\b[^|;&#\n]*?(?P<path>{SCRIPT_PATH})")
SCRIPT_END = re.compile(r"[\w.-]+\.(?:sh|bash|py)$")
# where a path string flows, in Python: the call or the spec key around it
RUN_CALLS = ("subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen",
             "os.system", "os.execv", "os.execvp", "runpy.run_path")
RUNNERS = ("bash", "sh", "python", "python3", "uv", "zsh")
DEPLOY_KEYS = ("path", "notebook_path", "python_file", "file", "main_file", "source")
READ_CALLS = ("open", "read_text", "read_bytes", "exists", "is_file", "load", "read")
def scan_scripts(work: Path) -> list[dict]:
    """Every script file in the repo (shell and Python): what another system's script call can name."""
    out = []
    for f in sorted(work.rglob("*")):
        if f.suffix in SCRIPT_EXT and f.is_file() and not any(p in (".git", "node_modules", ".venv", "__pycache__")
                                                              for p in f.parts):
            out.append({"file": str(f.relative_to(work))})
    return out


def script_tail(path: str) -> str:
    """A called path's literal end, the part another repo's file path can match: its trailing segments up to the
    first one holding a variable, a quote, ~ or .. (`$HERE/../scripts/compare.py` -> scripts/compare.py)."""
    segs = [x for x in path.replace("\\", "/").strip("\"'").split("/") if x not in ("", ".")]
    tail = []
    for x in reversed(segs):
        if any(c in x for c in "${}~\"'") or x == "..":
            break
        tail.insert(0, x)
    return "/".join(tail)


SCRIPT_DIR = re.compile(r"""\$\(\s*cd\s+["']?\$\(\s*dirname\s+["']?(?:\$0|\$\{BASH_SOURCE\[0\]\}|\$BASH_SOURCE)["']?\s*\)["']?"""
                        r"""\s*&&\s*pwd\s*\)|\$\(\s*dirname\s+["']?(?:\$0|\$\{BASH_SOURCE\[0\]\}|\$BASH_SOURCE)["']?\s*\)""")
CD_PWD = re.compile(r"""\$\(\s*cd\s+["']?([^"'()]+?)["']?\s*&&\s*pwd\s*\)""")
ASSIGN = re.compile(r"^\s*(?:export\s+|local\s+|readonly\s+|declare\s+)?([A-Za-z_]\w*)=(.*)$")
VAR = re.compile(r"\$\{([A-Za-z_]\w*)(?::?[-=?]([^}]*))?\}|\$([A-Za-z_]\w*)")


def _shell_value(raw: str) -> str:
    v = raw.strip().split(" #", 1)[0].strip().rstrip(";")
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v


SOURCE = re.compile(r"""^\s*(?:source|\.)\s+(.+?)\s*(?:[;&|]|$)""")


def shell_vars(text: str, f: str, work: Path | None = None, depth: int = 2) -> dict[str, str]:
    """A script's NAME=value assignments (the last one wins), with its folder for the usual idioms
    ($(dirname "$0"), $(cd "$(dirname "$0")" && pwd), BASH_SOURCE), as repo-relative text; a file it sources
    (`source X`, `. X`, X found in the repo) adds its own first, `depth` levels down."""
    here = posixpath.dirname(f) or "."
    out: dict[str, str] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        sm = SOURCE.match(line)
        if sm and work is not None and depth:
            p = expand(sm.group(1), out, f)
            if "$" not in p and (work / p).is_file():
                for k, v in shell_vars((work / p).read_text(errors="replace"), p, work, depth - 1).items():
                    out.setdefault(k, v)
        m = ASSIGN.match(line)
        if m:
            out[m.group(1)] = SCRIPT_DIR.sub(here, _shell_value(m.group(2)))
    return out


FUNC = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{?(.*)$")
POS = re.compile(r"\$\{?([1-9])\}?")


def shell_functions(lines: list[str]) -> dict[str, list[tuple[int, str]]]:
    """{function: [(line, text)]}: each `name() { ... }` body (a one-line one too), to the first line that is
    only `}` (or ends the one-liner)."""
    out: dict[str, list[tuple[int, str]]] = {}
    i = 0
    while i < len(lines):
        m = FUNC.match(lines[i])
        if m:
            body = [(i + 1, m.group(2))] if m.group(2).strip() else []
            if "}" in m.group(2):
                out[m.group(1)] = body
                i += 1
                continue
            j = i + 1
            while j < len(lines) and lines[j].strip() != "}":
                body.append((j + 1, lines[j]))
                j += 1
            out[m.group(1)] = body
            i = j
        i += 1
    return out


def expand(path: str, env: dict[str, str], f: str, depth: int = 4) -> str:
    """A shell path with its script's variables put in (a ${X:-d} default when X isn't assigned there), the
    script-folder idioms and $(cd X && pwd) resolved, and the result normalized when no variable is left."""
    here = posixpath.dirname(f) or "."
    p = SCRIPT_DIR.sub(here, path.strip("\"'"))
    for _ in range(depth):
        new = VAR.sub(lambda m: env.get(m.group(1) or m.group(3)) or (m.group(2) if m.group(2) is not None else m.group(0)), p)
        new = CD_PWD.sub(lambda m: m.group(1), SCRIPT_DIR.sub(here, new)).replace('"', "").replace("'", "")
        if new == p:
            break
        p = new
    return posixpath.normpath(p) if "$" not in p and not p.startswith("~") else p


def _parents(tree: ast.AST) -> dict:
    out = {}
    for n in ast.walk(tree):
        for c in ast.iter_child_nodes(n):
            out[c] = n
    return out


STRENGTH = {"names": 0, "reads": 1, "deploys": 2, "runs": 3}


def _best(actions) -> str:
    return max(actions, key=lambda a: STRENGTH[a], default="names")


def _py_action(node: ast.AST, parents: dict, known: dict | None = None) -> str:
    """runs, deploys, reads or names: the call or the spec key a path string flows into; `known`: {function name:
    {argument position or keyword: action}} (param_actions), so a path passed to a helper takes what the helper
    does with it."""
    cur = node
    while cur in parents:
        par = parents[cur]
        if isinstance(par, ast.Dict) and cur in par.values:
            key = par.keys[par.values.index(cur)]
            if isinstance(key, ast.Constant) and key.value in DEPLOY_KEYS:
                return "deploys"
        if isinstance(par, ast.keyword) and par.arg in DEPLOY_KEYS:
            return "deploys"
        if isinstance(par, (ast.List, ast.Tuple)) and par.elts and isinstance(par.elts[0], ast.Constant) \
                and str(par.elts[0].value) in RUNNERS:
            return "runs"
        if isinstance(par, ast.Attribute) and isinstance(parents.get(par), ast.Call) and parents[par].func is par:
            if par.attr in READ_CALLS:   # a method called on the path: (sdir / s).read_text()
                return "reads"
            if "upload" in par.attr:
                return "deploys"
        if isinstance(par, ast.Call) and cur is not par.func:
            name = ast.unparse(par.func)
            last = name.rsplit(".", 1)[-1]
            if name in RUN_CALLS:
                return "runs"
            if "upload" in last or last in ("import_", "import_file", "put") or ("workspace" in name and "import" in last):
                return "deploys"
            if last in READ_CALLS:
                return "reads"
            got = (known or {}).get(last)
            if got:
                key = par.args.index(cur) if cur in par.args else None
                if key is None and isinstance(parents.get(cur), ast.keyword):
                    key = parents[cur].arg
                if key is not None and got.get(key, "names") != "names":
                    return got[key]
        if isinstance(par, ast.keyword) and isinstance(parents.get(par), ast.Call) and (known or {}).get(
                ast.unparse(parents[par].func).rsplit(".", 1)[-1], {}).get(par.arg, "names") != "names":
            return known[ast.unparse(parents[par].func).rsplit(".", 1)[-1]][par.arg]
        cur = par
    return "names"


def _uses_action(tree: ast.AST, parents: dict, name: str, known: dict, within: ast.AST | None = None, depth: int = 2) -> str:
    """The strongest action among a name's uses (in `within`, else the whole module); a `for x in NAME:` use counts
    as x's uses in the loop's body."""
    acts = []
    for n in ast.walk(within or tree):
        if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load):
            par = parents.get(n)
            if isinstance(par, (ast.For, ast.AsyncFor)) and n is par.iter and isinstance(par.target, ast.Name) and depth:
                acts.append(_uses_action(tree, parents, par.target.id, known, ast.Module(par.body, []), depth - 1))
            elif isinstance(par, ast.comprehension) and n is par.iter and isinstance(par.target, ast.Name) and depth:
                acts.append(_uses_action(tree, parents, par.target.id, known, parents.get(par), depth - 1))
            else:
                acts.append(_py_action(n, parents, known))
    return _best(acts)


def param_actions(trees: dict[str, ast.Module], rounds: int = 3) -> dict:
    """{function name: {argument position and name: action}}: what each function does with each parameter, across
    the files (a name defined in two files with different results is left out); `rounds` passes let it go through
    a helper calling a helper."""
    known: dict = {}
    parents = {f: _parents(t) for f, t in trees.items()}
    for _ in range(rounds):
        found: dict[str, list[dict]] = {}
        for f, t in trees.items():
            for fn in ast.walk(t):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                params = [a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs]
                offset = 1 if params and params[0] in ("self", "cls") else 0
                acts = {}
                for i, p in enumerate(params):
                    a = _uses_action(t, parents[f], p, known, ast.Module(fn.body, []))
                    if a != "names":
                        acts[p] = a
                        if i >= offset:
                            acts[i - offset] = a
                if acts:
                    found.setdefault(fn.name, []).append(acts)
        new = {k: v[0] for k, v in found.items() if all(x == v[0] for x in v)}
        if new == known:
            break
        known = new
    return known


def py_script_paths(f: str, text: str, known: dict | None = None) -> list[dict]:
    """The script paths a Python file names, each with what it does with it: the whole string expression
    evaluated (pyvalue: +, f-strings, os.path.join, Path /, comprehensions, loop variables, constants); a path
    passed to a function takes what the function does with that parameter (`known`: param_actions), and a
    module-level constant takes the strongest of its uses."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    mod = pyvalue.Module.parse(text)
    parents = _parents(tree)
    build = (ast.BinOp, ast.JoinedStr, ast.FormattedValue)
    out, seen = [], set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call, ast.ListComp, ast.Name)):
            continue
        if isinstance(node, ast.Name) and not (isinstance(parents.get(node), ast.Call) and node in parents[node].args):
            continue   # a name counts where it's passed to a call (open(f), run(path))
        if isinstance(node, ast.Constant) and not isinstance(node.value, str):
            continue
        if isinstance(node, ast.Call) and ast.unparse(node.func) not in ("os.path.join", "Path", "pathlib.Path"):
            continue
        par = parents.get(node)
        if isinstance(par, build) or isinstance(par, ast.ListComp) and node is par.elt or \
                isinstance(par, ast.Call) and ast.unparse(par.func) in ("os.path.join", "Path", "pathlib.Path"):
            continue   # part of a bigger string expression: that one is evaluated
        if isinstance(par, ast.Expr) and isinstance(node, ast.Constant):
            continue   # a docstring
        up, inside = par, False
        while up is not None and not inside:
            inside = isinstance(up, (ast.ListComp, ast.GeneratorExp, ast.SetComp))
            up = parents.get(up)
        if inside:
            continue   # part of a comprehension: the comprehension is evaluated
        for v in mod.values(node, scope=mod.scopes_at(getattr(node, "lineno", 0))):
            v = v.strip()
            if SCRIPT_END.search(v) and " " not in v and (key := (node.lineno, v)) not in seen:
                seen.add(key)
                act = _py_action(node, parents, known)
                if act == "names":   # a constant: what its uses do with it
                    holder = parents.get(node)
                    while isinstance(holder, (ast.List, ast.Tuple, ast.Set)):
                        holder = parents.get(holder)
                    if isinstance(holder, ast.Assign) and parents.get(holder) is tree and len(holder.targets) == 1 \
                            and isinstance(holder.targets[0], ast.Name):
                        act = _uses_action(tree, parents, holder.targets[0].id, known or {})
                out.append({"line": node.lineno, "path": v, "action": act})
    return out


def scan_script_calls(work: Path, scripts: list[dict]) -> list[dict]:
    """Each place a script is run, deployed, read or named, with its action: shell lines (bash, sh, source, .,
    python, uv run, the path as the command: runs; databricks workspace import / fs cp: deploys; cat, sed, grep:
    reads), the script's own variables put in; and Python's script paths (py_script_paths). The path as written,
    as resolved, and its literal tail."""
    out = []
    trees = {}
    for s in scripts:   # first, what every function does with its parameters (across the repo)
        if s["file"].endswith(".py"):
            try:
                trees[s["file"]] = ast.parse((work / s["file"]).read_text(errors="replace"))
            except (SyntaxError, ValueError, OSError):
                pass
    known = param_actions(trees)
    for s in scripts:
        f = s["file"]
        try:
            text = (work / f).read_text(errors="replace")
        except OSError:
            continue
        found: list[tuple[int, str, str, str]] = []   # line, path as written, resolved, action
        if f.endswith(".py"):
            found = [(h["line"], h["path"], h["path"], h["action"]) for h in py_script_paths(f, text, known)]
        else:
            env = shell_vars(text, f, work)
            lines = text.splitlines()
            funcs = shell_functions(lines)

            def line_paths(body: str) -> dict[str, str]:
                acts: dict[str, str] = {}
                for rx, act in ((SHELL_READ, "reads"), (SHELL_DEPLOY, "deploys"), (SHELL_CMD, "runs"), (SHELL_RUN, "runs")):
                    for m in rx.finditer(body):
                        acts[m.group("path")] = act   # later patterns win: runs over deploys over reads
                return acts
            fpaths = {name: [(h, a) for _, t in body for h, a in line_paths(t.split(" #", 1)[0]).items() if POS.search(h)]
                      for name, body in funcs.items()}
            for i, line in enumerate(lines, 1):
                body = line.split(" #", 1)[0] if not line.lstrip().startswith("#") else ""
                found += [(i, h, expand(h, env, f), a) for h, a in line_paths(body).items()]
                words = body.replace("&&", " ").replace(";", " ").split()
                for k, w in enumerate(words):   # a call of one of its functions: its $1.. paths, the arguments put in
                    if w in fpaths and fpaths[w] and not body.lstrip().startswith(w + "()"):
                        args = [x.strip("\"'") for x in words[k + 1:k + 10]]
                        for h, a in fpaths[w]:
                            filled = POS.sub(lambda m: args[int(m.group(1)) - 1] if int(m.group(1)) <= len(args) else m.group(0), h)
                            found.append((i, h, expand(filled, env, f), a))
        for i, h, resolved, act in found:
            tail = script_tail(resolved)
            if tail and tail.rsplit("/", 1)[-1] != Path(f).name:
                out.append({"file": f, "line": i, "path": h, "resolved": resolved, "tail": tail, "action": act})
    return out


def scan_faces(work: Path, src: Path, ref: str, files: list[str]) -> dict[str, list[dict]]:
    jobs = scan_jobs(work)
    job_files = {t["file"] for t in jobs["tasks"] if t["file"]}
    tables = fill_sql_params(scan_tables(work, sorted(set(files) | job_files)), jobs["tasks"])
    controls, limits = scan_controls_and_limits(work, src, ref, sorted(set(files) | job_files), jobs, tables)
    scripts = scan_scripts(work)
    return {**jobs, "table_uses": tables, "controls": controls, "limits": limits,
            "imports": scan_imports(work, files), "packages": scan_packages(work), "scripts": scripts,
            "script_calls": scan_script_calls(work, scripts)}


def write_faces(db: sqlite3.Connection, data: dict[str, list[dict]]) -> None:
    for table, rows in data.items():
        db.execute(f"DROP TABLE IF EXISTS {table}")
        if not rows:
            db.execute(f"CREATE TABLE {table} (empty TEXT)")
            continue
        cols = list(rows[0])
        db.execute(f"CREATE TABLE {table} ({', '.join(chr(34) + c + chr(34) for c in cols)})")
        db.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(cols))})",
                       [tuple(r.get(c) for c in cols) for r in rows])
    db.commit()
