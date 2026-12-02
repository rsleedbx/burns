# Vendored copy of shared unit 'codegraph': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""Build a CodeGraph index (tree-sitter + SQLite) of a repo at a git ref, in a sparse worktree of its own.

    from codegraph_build import build, install
    commit, db = build(src=Path("~/src/big-repo").expanduser(), work=Path("~/src/big-repo-worktrees/x").expanduser(),
                       ref="origin/master", paths=["/arcion/replicant-*/src/main/", "!**/test/**"])
    snap = snapshot(db, Path("~/.cache/blackbox/big-repo") / commit[:12])   # keep this commit's index

    python3 -I codegraph_build.py --install                                  # CodeGraph, pinned, telemetry off
    python3 -I codegraph_build.py --src ~/src/big-repo --work ~/w/x --ref origin/master --paths-file paths.txt

The worktree is detached and sparse (only `paths`, gitignore-style, `!` to leave out), so the source
checkout is never touched. The first build runs `codegraph init`, later ones `codegraph sync`. `snapshot`
copies the index through SQLite's backup (a consistent copy with the WAL), so an index per commit can
be kept and compared while the worktree moves on.

Standard library only. Shared by the blackbox skill and other code tools.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

CODEGRAPH_VERSION = "1.6.2"
PREFIX = Path(os.environ.get("CODEGRAPH_PREFIX", Path.home() / ".local/codegraph"))
CG = PREFIX / "node_modules/.bin/codegraph"
QUIET_ENV = {"CODEGRAPH_TELEMETRY": "0", "DO_NOT_TRACK": "1"}


def git(repo: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          input=stdin).stdout.strip()


def install(version: str = CODEGRAPH_VERSION) -> str:
    """Install the pinned CodeGraph under PREFIX and turn its telemetry off. Returns its version."""
    subprocess.run(["npm", "install", "--prefix", str(PREFIX), "--no-fund", "--no-audit",
                    f"@colbymchenry/codegraph@{version}"], check=True, capture_output=True)
    subprocess.run([str(CG), "telemetry", "off"], check=True, capture_output=True)
    return subprocess.run([str(CG), "--version"], check=True, capture_output=True, text=True).stdout.strip()


def sparse_worktree(src: Path, work: Path, ref: str, paths: list[str]) -> str:
    """A detached sparse worktree of src at ref holding only `paths`. Returns the commit it's at."""
    if not (work / ".git").exists():
        work.parent.mkdir(parents=True, exist_ok=True)
        git(src, "worktree", "add", "-q", "--no-checkout", "--detach", str(work), ref)
        git(work, "sparse-checkout", "init", "--no-cone")
    git(work, "sparse-checkout", "set", "--no-cone", "--stdin", stdin="\n".join(paths) + "\n")
    git(work, "checkout", "-q", "--detach", ref)
    return git(work, "rev-parse", "HEAD")


def index(work: Path) -> Path:
    """Build or sync the worktree's CodeGraph index. Returns the database's path."""
    if not CG.exists():
        sys.exit(f"no CodeGraph at {CG}: run codegraph_build.py --install")
    db = work / ".codegraph/codegraph.db"
    step = "sync" if db.exists() else "init"
    subprocess.run([str(CG), step, "."], cwd=work, env={**os.environ, **QUIET_ENV}, check=True, capture_output=True)
    return db


def build(src: Path, work: Path, ref: str, paths: list[str]) -> tuple[str, Path]:
    """The worktree at ref, indexed: (commit, database path)."""
    commit = sparse_worktree(src, work, ref, paths)
    return commit, index(work)


def snapshot(db: Path, dest_dir: Path) -> Path:
    """A consistent copy of an index in dest_dir (kept per commit by the caller). Returns the copy's path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / "codegraph.db"
    with sqlite3.connect(db) as live, sqlite3.connect(out) as copy:
        live.backup(copy)
    return out


def status(work: Path) -> str:
    """CodeGraph's one-line summary of the worktree's index (files and nodes)."""
    out = subprocess.run([str(CG), "status", "."], cwd=work, env={**os.environ, **QUIET_ENV},
                         capture_output=True, text=True).stdout
    return " ".join(" ".join(ln.split()) for ln in out.splitlines() if ln.strip().startswith(("Files:", "Nodes:")))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--src", type=Path)
    ap.add_argument("--work", type=Path)
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--paths-file", type=Path, help="one sparse path per line ('!' to leave out); '-' reads stdin")
    a = ap.parse_args(argv)
    if a.install:
        print(install())
        return 0
    if not (a.src and a.work and a.paths_file):
        ap.error("--src, --work and --paths-file are needed to build")
    text = sys.stdin.read() if str(a.paths_file) == "-" else a.paths_file.read_text()
    paths = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    commit, _db = build(a.src.expanduser(), a.work.expanduser(), a.ref, paths)
    print(f"codegraph index at {commit[:12]} ({git(a.work.expanduser(), 'log', '-1', '--format=%cs')}) in {a.work}: "
          f"{status(a.work.expanduser())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
