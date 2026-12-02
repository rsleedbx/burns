"""copied_blocks: blocks copied and pasted across a repo's files (jscpd), for the backlog report.

jscpd (https://github.com/kucherenko/jscpd) finds runs of tokens that repeat, in 150+ formats: inside functions too,
and in YAML, Markdown and shell outside functions, which the function index doesn't see. It doesn't judge meaning:
the same job written in other words is the index's and the judge's to find. Needs Node (`npx`). Without it: in a
terminal it asks whether to install it (the command below) and installs only on yes; run by an agent or a script, the
report says Node is missing and how to install it, and goes on: the agent asks the user, and installs nothing
without a yes. The version is pinned so two reports compare.

Ignored: tests, lock files, data files, caches, the repo's `ignore` globs in repos.json, and its `jscpd_ignore`
globs (files generated from one template, for example).
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

JSCPD = "jscpd@4"
MIN_TOKENS = 50
DEFAULT_IGNORE = ["**/node_modules/**", "**/.venv/**", "**/venv/**", "**/__pycache__/**", "**/.git/**", "**/*.lock",
                  "**/uv.lock", "**/package-lock.json", "**/*.csv", "**/*.jsonl", "**/tests/**", "**/test_*.py",
                  "**/*_test.py", "**/*.test.*", "**/dist/**", "**/build/**"]


def ignore_globs(cfg: dict[str, Any], repo: str) -> list[str]:
    """jscpd globs: the defaults, then the repo's ignore and jscpd_ignore (repo-relative fnmatch patterns)."""
    extra = list((cfg.get("ignore") or {}).get(repo) or []) + list((cfg.get("jscpd_ignore") or {}).get(repo) or [])
    return DEFAULT_IGNORE + [p if p.startswith("**/") else f"**/{p}" for p in extra]


def install_command() -> str:
    if platform.system() == "Darwin" and shutil.which("brew"):
        return "brew install node"
    if shutil.which("apt-get"):
        return "sudo apt-get install -y nodejs npm"
    return "install Node from https://nodejs.org"


def ensure_node(ask=None) -> str:
    """'' when npx is there (or was installed on a yes), else why not. ask(question) -> bool; default: a terminal
    prompt when stdin is one, else no question (an agent asks the user instead)."""
    if shutil.which("npx"):
        return ""
    cmd = install_command()
    if ask is None and sys.stdin.isatty() and sys.stderr.isatty():
        def ask(q: str) -> bool:
            print(q, end=" ", file=sys.stderr, flush=True)
            return input().strip().lower() in ("y", "yes")
    if ask is None or cmd.startswith("install Node from") or not ask(f"jscpd needs Node. Install it now ({cmd})? [y/N]"):
        return f"Node (npx) isn't installed. Ask before installing it: {cmd}"
    r = subprocess.run(cmd.split(), check=False)
    if r.returncode != 0 or not shutil.which("npx"):
        return f"installing Node failed ({cmd}, exit {r.returncode})"
    return ""


def run(root: Path, ignore: list[str], timeout_s: int = 900, ask=None, others: list[Path] | None = None,
        label=None) -> tuple[list[dict[str, Any]], str]:
    """(clones, '') or ([], why not). A clone: format, lines, a and b (file, start, end), relative to root.
    others: folders of other repos scanned with root, and only the clones between root and one of them kept (the
    copies a repo made of the code it uses); their files are named by label(path) (default: the absolute path)."""
    missing = [str(p) for p in [root, *(others or [])] if not Path(p).is_dir()]
    if missing:
        return [], f"no such folder: {', '.join(missing)}"
    why = ensure_node(ask)
    if why:
        return [], why
    with tempfile.TemporaryDirectory() as out:
        cmd = ["npx", "--yes", JSCPD, "--silent", "--reporters", "json", "--output", out, "--min-tokens", str(MIN_TOKENS),
               "--ignore", ",".join(ignore),
               # with others: every path absolute (given "." and an absolute path, jscpd reads only one of them), and
               # --no-gitignore: jscpd's reader drops a tree whose .gitignore is "*" plus "!dir/**" exceptions (all
               # of ~/.claude, the shared masters included). Only blocks between root and the others are kept, so
               # generated files on one side add nothing
               *(["--no-gitignore", str(root.resolve()), *[str(o.resolve()) for o in others]] if others else ["."])]
        try:   # from the repo's root, so the files it names are repo-relative
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False, cwd=root)
        except subprocess.TimeoutExpired:
            return [], f"jscpd took over {timeout_s} s"
        report = Path(out) / "jscpd-report.json"
        if not report.exists():
            return [], f"jscpd: {((r.stderr or r.stdout).strip().splitlines() or ['no report'])[-1][:200]}"
        data = json.loads(report.read_text())

    def resolved(name: str) -> Path:   # jscpd names files relative to where it runs, outside ones as ../..
        p = Path(name)
        return (p if p.is_absolute() else root / p).resolve()

    def inside(name: str) -> bool:
        try:
            resolved(name).relative_to(root.resolve())
            return True
        except ValueError:
            return False

    def rel(name: str) -> str:
        if not inside(name):
            return label(resolved(name)) if label else str(resolved(name))
        return str(resolved(name).relative_to(root.resolve()))
    dups = data.get("duplicates") or []
    if others:   # only root's copies of the others' code (and theirs of root's), not each repo's own repeats
        dups = [d for d in dups if inside(d["firstFile"]["name"]) != inside(d["secondFile"]["name"])]
    return [{"format": d.get("format", ""), "lines": d.get("lines", 0),
             "a": (rel(d["firstFile"]["name"]), d["firstFile"]["start"], d["firstFile"]["end"]),
             "b": (rel(d["secondFile"]["name"]), d["secondFile"]["start"], d["secondFile"]["end"])}
            for d in dups], ""


def render(clones: list[dict[str, Any]], why_not: str = "", top: int = 40,
           title: str = "Copied blocks (jscpd)") -> str:
    lines = [f"## {title}", ""]
    if why_not:
        return "\n".join(lines + [f"Not run: {why_not}.", ""])
    if not clones:
        return "\n".join(lines + ["None found.", ""])
    by_format = Counter(c["format"] for c in clones)
    pairs: Counter[tuple[str, str]] = Counter()
    for c in clones:
        pairs[tuple(sorted((c["a"][0], c["b"][0])))] += c["lines"]
    lines += [(f"{len(clones)} blocks copied ({', '.join(f'{n} {f}' for f, n in by_format.most_common())}), "
               f"{sum(c['lines'] for c in clones)} lines. Text copies only: a block repeated as is, not a job done "
               "twice in other words (the clusters above). Biggest file pairs first:"), "",
              "| Lines | File | File |", "|---|---|---|"]
    for (a, b), n in pairs.most_common(top):
        lines.append(f"| {n} | `{a}` | `{b}` |" if a != b else f"| {n} | `{a}` | (the same file) |")
    if len(pairs) > top:
        lines.append(f"\n{len(pairs) - top} more file pairs not shown.")
    lines += ["", "The blocks, biggest first:", ""]
    for c in sorted(clones, key=lambda c: -c["lines"])[:top]:
        (fa, sa, ea), (fb, sb, eb) = c["a"], c["b"]
        lines.append(f"- {c['lines']} lines ({c['format']}): `{fa}:{sa}-{ea}` ~ `{fb}:{sb}-{eb}`")
    lines.append("")
    return "\n".join(lines)
