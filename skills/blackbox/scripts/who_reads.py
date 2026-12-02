"""who_reads: every place a file name, key, tag or other literal is used, without a build (the working tree, now).

    blackbox.py who-reads <needle> [--in <folder>]...      (default: the repo of the current directory)

Each hit (`git grep -F`, so any text: `_plan.yaml`, `-- name:`, `lfc_medallion_route`) is put in one group:
  write      the line writes it: open(..., "w"/"a"), write_text, json/yaml dump, a shell redirect, SET TAGS, INSERT,
             MERGE, CREATE
  read       the line reads it: open, read_text, json/yaml load, exists, a SQL FROM or SHOW TAGS, cat, sed, grep
  constant   a module constant holds it (ROUTE_TAG = "lfc_medallion_route"); the constant's own uses follow, one hop,
             grouped the same way and marked `via ROUTE_TAG`
  names      code that names it some other way (a parameter default, a dict key, a comparison)
  comment    a comment or a docstring
  doc        a .md, .rst or .txt page
with the function around it (the reuse skill's reuse_index.functions: Python by ast, shell and JS by their braces). The
words read and write are guesses from the line alone; open the line when it matters.

An I/O index can answer first. repos.json "io_index": {"repo": <name in repos>, "command": [<argv, run in that repo,
with the needle and --json appended>], "scope": <a YAML file in that repo whose `repos:` keys are the repos it
indexes>, "label": <shown name>}. When a folder searched is in its scope, its facts print first: the operation (read,
write, delete, run, call), where it runs, the function and the sub-commands it runs under, and the data key a value
came from. Those are facts, not guesses; the text groups still follow for the names, comments and docs it doesn't
track. No "io_index": text matches only. WHO_READS_NO_INDEX=1 leaves it out.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "reuse/scripts"))   # the sibling skill
try:
    from reuse_index import (
        functions,  # the enclosing function's line range, one parser for both skills
    )
except ImportError:   # the reuse skill not installed: no enclosing functions
    def functions(text: str, path: str) -> list[dict]:
        return []

DOC_EXT = {".md", ".rst", ".txt"}
GROUPS = ("write", "read", "constant", "names", "comment", "doc")
# Python and SQL: the operation on the line (the needle is usually its argument)
WRITE = re.compile(r"""open\([^)]*,\s*["'][wax]|\.write_text\(|\.write\(|json\.dump\(|yaml\.(safe_)?dump\(|"""
                   r"""\bSET\s+TAGS\b|\bINSERT\b|\bMERGE\b|\bCREATE\b|shutil\.copy|\.to_csv\(|\.saveAsTable\(""",
                   re.IGNORECASE)
READ = re.compile(r"""open\(|\.read_text\(|\.read\(|json\.loads?\(|yaml\.(safe_)?load\(|\.exists\(|os\.path\.exists|"""
                  r"""\bFROM\b|\bSHOW\s+TAGS\b|spark\.table\(|\.load\(|\bfrom_file\b""", re.IGNORECASE)
# shell: where the needle sits decides (a redirect's target, a copy's last argument, a tool's input)
SH_TOOLS_READ = r"(?:cat|sed|grep|head|tail|jq|yq|awk|source|\.|diff|wc|sort)"
COPY = re.compile(r"\b(?:cp|mv|rsync|(?:dbx|databricks)\s+fs\s+cp)\s+(.*)")
CONST = re.compile(r"^([A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=\s*[rbfu]*[\"']")
COMMENT_MARKS = {".py": ("#",), ".sh": ("#",), ".bash": ("#",), ".yaml": ("#",), ".yml": ("#",), ".toml": ("#",),
                 ".sql": ("--",), ".js": ("//", "/*", "*"), ".ts": ("//", "/*", "*"), ".tsx": ("//", "/*", "*"),
                 ".jsx": ("//", "/*", "*")}
SHELL = {".sh", ".bash", ""}


def grep(folder: Path, needle: str, word: bool = False) -> list[tuple[str, int, str]]:
    """(path relative to folder, line, text) of every line holding needle, in the files git lists (tracked or not)."""
    args = ["git", "-C", str(folder), "grep", "-n", "-I", "--untracked", "-F", *(["-w"] if word else []), "-e", needle,
            "--", "."]
    res = subprocess.run(args, capture_output=True, text=True, check=False)
    out = []
    for ln in res.stdout.splitlines():
        path, _, rest = ln.partition(":")
        num, _, text = rest.partition(":")
        if num.isdigit():
            out.append((path, int(num), text))
    return out


def docstring_lines(text: str) -> set[int]:
    """The lines of a Python file's docstrings (module, class, function): they describe, they don't run."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant) \
                    and isinstance(first.value.value, str):
                out.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return out


class Files:
    """Each file's text, docstring lines and functions, read once."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.cache, self.text = folder, {}, {}

    def get(self, rel: str) -> tuple[set[int], list[dict]]:
        if rel not in self.cache:
            try:
                text = (self.folder / rel).read_text(errors="replace")
            except OSError:
                text = ""
            docs = docstring_lines(text) if rel.endswith(".py") else set()
            self.cache[rel] = (docs, functions(text, rel))
        return self.cache[rel]

    def lines(self, rel: str) -> list[str]:
        if rel not in self.text:
            try:
                self.text[rel] = (self.folder / rel).read_text(errors="replace").splitlines()
            except OSError:
                self.text[rel] = []
        return self.text[rel]

    def function_at(self, rel: str, line: int) -> str:
        around = [f for f in self.get(rel)[1] if f["line"] <= line < f["line"] + f["lines"]]
        return min(around, key=lambda f: f["lines"])["name"] if around else ""


def shell_group(text: str, needle: str) -> str:
    """write, read or names, from where the needle sits on a shell line."""
    n = re.escape(needle)
    tail = r"""[^\s"';|&<>]*"""
    if re.search(r">{1,2}\s*[\"']?" + tail + n, text) or re.search(r"\btee\s+(?:-a\s+)?[\"']?" + tail + n, text) \
            or re.search(r"\byq\s+(?:-\w+\s+)*-i\b.*" + n, text):
        return "write"
    m = COPY.search(text)
    if m and needle in m.group(1):
        args = re.findall(r"""\"[^\"]*\"|'[^']*'|\S+""", re.split(r"\s(?:[|&;]|>{1,2}|2>)", m.group(1))[0])
        args = [a for a in args if not a.startswith("-")]
        return "write" if args and needle in args[-1] else "read"
    if re.search(r"<\s*[\"']?" + tail + n, text) or re.search(r"\[\[?\s+-[efsrd]\s+[\"']?" + tail + n, text) \
            or re.search(r"\b" + SH_TOOLS_READ + r"\b.*" + n, text):   # .*: a jq/yq/awk program has | inside quotes
        return "read"
    return "names"


def statement(lines: list[str], line: int, back: int = 8) -> str:
    """A shell line with the lines its statement started on: back while the line before ends with a backslash or
    leaves a single quote open (yq -i '<program>' on one line, the file after the program on the next)."""
    start = line - 1
    while start > 0 and line - 1 - start < back:
        joined = "\n".join(lines[start:line])
        if lines[start - 1].rstrip().endswith("\\") or joined.count("'") % 2 == 1:
            start -= 1
        else:
            break
    return "\n".join(lines[start:line])


def group_of(rel: str, line: int, text: str, files: Files, needle: str) -> str:
    suffix = Path(rel).suffix
    if suffix in DOC_EXT:
        return "doc"
    s = text.strip()
    if s.startswith(COMMENT_MARKS.get(suffix, ("#",))) or line in files.get(rel)[0]:
        return "comment"
    if suffix == ".py" and CONST.match(s):
        return "constant"
    if suffix in SHELL:
        return shell_group(statement(files.lines(rel), line).replace("\n", " "), needle)
    if WRITE.search(s):
        return "write"
    if READ.search(s):
        return "read"
    return "names"


def who_reads(needle: str, folders: list[Path]) -> dict[str, list[dict]]:
    """{group: [{folder, path, line, function, text, via}]}, the module docstring's groups."""
    out: dict[str, list[dict]] = {g: [] for g in GROUPS}
    for folder in folders:
        files = Files(folder)
        consts = []
        for rel, line, text in grep(folder, needle):
            g = group_of(rel, line, text, files, needle)
            out[g].append({"folder": str(folder), "path": rel, "line": line, "function": files.function_at(rel, line),
                           "text": text.strip()[:160], "via": ""})
            if g == "constant":
                consts.append((CONST.match(text.strip()).group(1), rel, line))
        seen = {(h["path"], h["line"]) for hits in out.values() for h in hits if h["folder"] == str(folder)}
        for name, crel, cline in consts:   # one hop: where the constant itself is used
            for rel, line, text in grep(folder, name, word=True):
                if (rel, line) == (crel, cline) or (rel, line) in seen:   # listed already (the needle is the name)
                    continue
                seen.add((rel, line))
                g = group_of(rel, line, text, files, name)
                out["names" if g == "constant" else g].append(
                    {"folder": str(folder), "path": rel, "line": line, "function": files.function_at(rel, line),
                     "text": text.strip()[:160], "via": name})
    return out


def render(needle: str, found: dict[str, list[dict]], several: bool) -> str:
    total = sum(map(len, found.values()))
    lines = [f"{needle!r}: {total} places" + ("" if total else " (none: check the spelling, or --in another folder)")]
    for g in GROUPS:
        if not found[g]:
            continue
        lines.append(f"\n{g} ({len(found[g])})")
        for h in found[g]:
            where = (f"{Path(h['folder']).name}:" if several else "") + f"{h['path']}:{h['line']}"
            fn = f" {h['function']}()" if h["function"] else ""
            via = f" via {h['via']}" if h["via"] else ""
            lines.append(f"  {where}{fn}{via}  {h['text']}")
    return "\n".join(lines)


def _lists() -> list[dict]:
    """reuse-first's repos.json, then the repos you edited in (seen-repos.json); a missing or bad file is skipped."""
    home = Path(os.environ.get("REUSE_FIRST_HOME", Path.home() / ".claude/reuse-first"))
    out = []
    for f in (home / "repos.json", home / "seen-repos.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def known_folder(name: str) -> Path | None:
    """A repo's folder by name from reuse-first's lists (repos.json, then the repos you edited in), else `name`
    as a folder."""
    for d in _lists():
        r = d.get("repos", d)
        p = r.get(name) if isinstance(r, dict) else None
        if isinstance(p, str) and Path(p).expanduser().is_dir():
            return Path(p).expanduser()
    return Path(name).expanduser() if Path(name).expanduser().is_dir() else None


INDEX_OPS = ("write", "delete", "read", "run", "call")


def index_config() -> dict | None:
    """repos.json "io_index" with its repo's folder resolved, or None when it isn't set up."""
    cfg = next((d["io_index"] for d in _lists() if isinstance(d.get("io_index"), dict)), None)
    if not cfg or not cfg.get("command") or not cfg.get("scope"):
        return None
    folder = known_folder(str(cfg.get("repo", "")))
    return {**cfg, "folder": folder, "label": cfg.get("label") or "io index"} if folder else None


def index_scope(folder: Path, scope: str) -> list[str]:
    """The repos the index covers: the keys under `repos:` in its scope file (read as text: no PyYAML needed)."""
    try:
        text = (folder / scope).read_text()
    except OSError:
        return []
    block = re.search(r"^repos:\n((?:[ \t].*\n|\n)*)", text, re.MULTILINE)
    return re.findall(r"^  ([\w.-]+):[ \t]*$", block.group(1), re.MULTILINE) if block else []


def index_facts(needle: str, folders: list[Path]) -> tuple[list[dict], str]:
    """The I/O index's facts about the needle when a folder searched is in its scope, one per site (sub-commands
    merged), and a note when it should have answered and couldn't. ([], "") when it doesn't apply."""
    cfg = None if os.environ.get("WHO_READS_NO_INDEX") else index_config()
    if not cfg:
        return [], ""
    tools, label = cfg["folder"], cfg["label"]
    roots = [p.resolve() for p in map(known_folder, index_scope(tools, cfg["scope"])) if p]
    if not any(f == r or r in f.parents for f in folders for r in roots):
        return [], ""
    argv = [str(tools / a) if (tools / a).is_file() else a for a in cfg["command"]]
    try:
        run = subprocess.run([*argv, needle, "--json"], capture_output=True, text=True, timeout=60, cwd=tools,
                             check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f"{label} didn't answer ({e.__class__.__name__}); text matches only"
    if run.returncode not in (0, 1):   # 1: nothing found
        return [], f"{label} failed: {(run.stderr.strip().splitlines() or ['exit ' + str(run.returncode)])[-1]}"
    low, merged = needle.lower(), {}
    for raw in run.stdout.splitlines():
        try:
            f = json.loads(raw)
        except ValueError:
            continue
        if low not in (f.get("target", "") + " " + " ".join(f.get("via", []))).lower():
            continue   # matched only on the process's own name
        key = (f.get("op"), f.get("target"), f.get("file"), f.get("line"))
        if key in merged:
            if f.get("branch") and f["branch"] not in merged[key]["branches"]:
                merged[key]["branches"].append(f["branch"])
        else:
            merged[key] = {**f, "branches": [f["branch"]] if f.get("branch") else []}
    for f in merged.values():
        f["direct"] = low in f.get("target", "").lower()   # else it only uses a value read from the needle
    order = {op: i for i, op in enumerate(INDEX_OPS)}
    return sorted(merged.values(), key=lambda f: (not f["direct"], order.get(f.get("op"), 9), f.get("file", ""),
                                                  f.get("line", 0))), ""


def render_index(facts: list[dict], note: str, label: str = "io index") -> str:
    if note:
        return note + "\n"
    if not facts:
        return ""
    direct = sum(f["direct"] for f in facts)
    lines = [f"{label} (parsed): {direct} sites on it, {len(facts) - direct} using a value read from it"]
    shown = None
    for f in facts:
        if f["direct"] != shown:
            shown = f["direct"]
            lines.append("on it" if shown else "using a value read from it (via)")
        br = f" [{', '.join(f['branches'])}]" if f["branches"] else ""
        via = f" via {', '.join(f['via'])}" if f.get("via") else ""
        where = f" @{f['where']}" if f.get("where") else ""
        lines.append(f"  {f.get('op', ''):<6} {f.get('kind', ''):<10} {f.get('target', '')}{where}  "
                     f"{f.get('file', '')}:{f.get('line', '')} {f.get('func', '')}(){br}{via}")
    return "\n".join(lines) + "\n\n"


def main(needle: str, folders: list[Path]) -> int:
    if not folders:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
        folders = [Path(top.stdout.strip() or ".")]
    missing = [str(f) for f in folders if not f.is_dir()]
    if missing:
        print(f"no such folder: {', '.join(missing)}", file=sys.stderr)
        return 2
    folders = [f.resolve() for f in folders]
    print(render_index(*index_facts(needle, folders), (index_config() or {}).get("label", "")) + render(needle, who_reads(needle, folders), len(folders) > 1))
    return 0
