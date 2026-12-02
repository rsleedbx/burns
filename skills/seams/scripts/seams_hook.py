"""Claude Code PostToolUse hook (Write|Edit|MultiEdit): after an edit, say when it changed where code belongs.

    python3 -I ~/.claude/skills/seams/scripts/seams_hook.py

For a code file (Python, shell, JS/TS; tests left out) in a git checkout, it compares the file with its last
committed version (nothing, for a new file) against the rest of the checkout (seams.nudge), and tells Claude when the
change made the file reach something several other files already reach on their own (spread), or added a function
that does two jobs (mixed): the files involved, the one that holds most of that job, and the move to make now. Each
finding is said once per session. It never blocks: it adds context after the write, and any error is silent. A
checkout with more than MAX_FILES code files is skipped (a monorepo). SEAMS_HOOK_OFF=1 turns it off.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "reuse" / "scripts"))   # the index (reuse)
import reuse_index as ri

import iograph  # noqa: E402
import seams

MAX_FILES = 5000
TOLD = Path(os.environ.get("SEAMS_TOLD", Path.home() / ".cache" / "seams" / "told.json"))


def committed(root: Path, rel: str, ref: str = "HEAD") -> str:
    """The file at ref ('' when it isn't there: new, deleted, or ref unknown)."""
    got = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{rel}"], capture_output=True, text=True, check=False)
    return got.stdout if got.returncode == 0 else ""


def first_time(session: str, keys: list[str]) -> set[str]:
    """The keys not said yet in this session; records them (only the current session's keys are kept)."""
    try:
        told = json.loads(TOLD.read_text())
    except (OSError, ValueError):
        told = {}
    done = set(told.get(session, [])) if isinstance(told, dict) else set()
    new = {k for k in keys if k not in done}
    if new:
        TOLD.parent.mkdir(parents=True, exist_ok=True)
        TOLD.write_text(json.dumps({session: sorted(done | new)}))
    return new


def check(event: dict) -> str:
    """The note for Claude about this tool call, or ''."""
    if event.get("tool_name") not in ("Write", "Edit", "MultiEdit"):
        return ""
    path = Path((event.get("tool_input") or {}).get("file_path") or "")
    if not path.is_absolute() or not path.is_file() or not ri.is_code(path):
        return ""
    root = ri.repo_root(path)
    if root is None:
        return ""
    rel = str(path.resolve().relative_to(root.resolve()))
    if ri.is_test(rel):
        return ""
    paths = seams.repo_scope(root)
    n = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False).stdout
    if sum(ri.is_code(Path(x)) for x in n.split()) > MAX_FILES:
        return ""
    now = path.read_text(errors="replace")
    old = committed(root, rel)
    session = str(event.get("session_id") or "")
    io = iograph.hook_notes(root, path, now, old)   # the contracts and glossary: a misnamed input, a function with none
    io = io if io and first_time(session, [f"{root.name}:{rel}:io:{io}"]) else ""
    before = seams.scan(paths, overrides={path.resolve(): old})
    found = seams.nudge(paths, path, now, before=before)
    def key(f: dict) -> str:
        return f"{root.name}:{f['file']}:{f['function']}:{f['kind']}:{','.join(f['things'])}"
    fresh = first_time(session, [key(f) for f in found]) if found else set()
    note = seams.nudge_text([f for f in found if key(f) in fresh]) if fresh else ""
    return "\n\n".join(x for x in (note, io) if x)


def main() -> int:
    if os.environ.get("SEAMS_HOOK_OFF"):
        return 0
    try:
        note = check(json.load(sys.stdin))
    except Exception:   # a hook bug must never get in the way of an edit
        return 0
    if note:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": note}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
