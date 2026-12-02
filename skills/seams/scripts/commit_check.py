#!/usr/bin/env python3
"""Claude Code PreToolUse hook (Bash): before `git commit`, the edit hooks' checks on what the commit holds.

    python3 -I ~/.claude/skills/seams/scripts/commit_check.py

The Write/Edit hooks (seams_hook.py, nodup's dup_guard.py) see only edits made with those tools; a file changed by a
script, sed or a heredoc reaches a commit unchecked. For a Bash command that runs `git commit`, this takes each code
file the commit can hold (changed against HEAD, staged or not, and new files the command `git add`s; tests left out)
and asks the same questions with its HEAD text as "before":
  seams    the change made the file reach something 2+ other files reach on their own (spread)
  iograph  a parameter the glossary says is misnamed, a new public function with no contract line
  nodup    a function it adds is like existing code (the rule, the judge, neighbours by meaning)
Each finding is said once per session, in the same record as the edit hooks (a finding already said after an edit
stays quiet). When there is a new one, the commit is refused once with the findings; run it again to commit (after
the move, or with the reason in the message). Any error lets the commit through. SEAMS_HOOK_OFF=1 turns it off.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "reuse" / "scripts"))
sys.path.insert(0, str(HERE.parents[1] / "nodup" / "scripts"))
import reuse_index as ri  # noqa: E402

import iograph  # noqa: E402
import seams  # noqa: E402
from seams_hook import MAX_FILES, committed, first_time  # noqa: E402

MAX_CHANGED = 40   # code files checked per commit (a bigger commit is a move or a vendoring: the report's job)
COMMIT = re.compile(r"(?:^|[;&|(]\s*|\s)git\s+(?:-C\s+\S+\s+)?commit\b")


def where(command: str, cwd: str) -> Path:
    """The folder the command's git commit runs in: its `git -C <dir>`, else the last `cd <dir>` before it, else cwd."""
    head = command[:COMMIT.search(command).end()]
    m = re.search(r"git\s+-C\s+(\S+)\s+commit\b", head)
    if m:
        return Path(os.path.expanduser(m.group(1).strip("'\""))).resolve()
    cds = re.findall(r"(?:^|[;&|]\s*)cd\s+(\S+)", head)
    return Path(os.path.expanduser(cds[-1].strip("'\""))).resolve() if cds else Path(cwd or ".").resolve()


def added_paths(command: str, root: Path, at: Path) -> set[str]:
    """Files the command `git add`s by name (relative to root)."""
    out = set()
    for part in re.split(r"&&|;|\|\|", command):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        if words[:2] == ["git", "add"] or (len(words) > 3 and words[0] == "git" and words[1] == "-C" and words[3] == "add"):
            for w in words[2 if words[1] == "add" else 4:]:
                p = (at / w).resolve()
                if not w.startswith("-") and p.is_file() and p.is_relative_to(root.resolve()):
                    out.add(str(p.relative_to(root.resolve())))
    return out


def changed(root: Path, command: str, at: Path) -> list[str]:
    """The code files (tests left out) the commit can hold, relative to root."""
    got = subprocess.run(["git", "-C", str(root), "diff", "HEAD", "--name-only", "--diff-filter=AM", "-z"],
                         capture_output=True, text=True, check=False).stdout.split("\0")
    names = {x for x in got if x} | added_paths(command, root, at)
    return sorted(x for x in names if ri.is_code(Path(x)) and not ri.is_test(x) and (root / x).is_file())


def findings(root: Path, files: list[str], session: str) -> list[str]:
    """New findings (not said yet this session) for the files, as lines for Claude."""
    out: list[str] = []
    tops = sorted({root / f.split("/")[0] for f in files} - set(seams.repo_scope(root)))   # a new file's own folder
    paths = seams.repo_scope(root) + tops
    old = {f: committed(root, f) for f in files}
    before = seams.scan(paths, overrides={(root / f).resolve(): old[f] for f in files})

    def key(f: dict) -> str:   # seams_hook's key: a finding said after an edit isn't said again here
        return f"{root.name}:{f['file']}:{f['function']}:{f['kind']}:{','.join(f['things'])}"
    import dup_guard
    for rel in files:
        path = root / rel
        now = path.read_text(errors="replace")
        found = seams.nudge(paths, path, now, before=before)
        fresh = first_time(session, [key(f) for f in found]) if found else set()
        if fresh:
            out.append(seams.nudge_text([f for f in found if key(f) in fresh]))
        io = iograph.hook_notes(root, path, now, old[rel])
        if io and first_time(session, [f"{root.name}:{rel}:io:{io}"]):
            out.append(io)
        lines, pairs = dup_guard.matches(root, rel, path, old[rel], now)
        new = first_time(session, [f"{root.name}:{rel}:dup:{a}:{b}" for a, b in pairs]) if pairs else set()
        out += [ln for ln, (a, b) in zip(lines, pairs) if f"{root.name}:{rel}:dup:{a}:{b}" in new]
    return out


def check(event: dict) -> str:
    """The reason to refuse this commit once, or ''."""
    if event.get("tool_name") != "Bash":
        return ""
    command = (event.get("tool_input") or {}).get("command") or ""
    if not COMMIT.search(command):
        return ""
    at = where(command, event.get("cwd") or "")
    root = ri.repo_root(at)
    if root is None:
        return ""
    n = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False).stdout
    if sum(ri.is_code(Path(x)) for x in n.split()) > MAX_FILES:
        return ""
    files = changed(root, command, at)
    if not files or len(files) > MAX_CHANGED:
        return ""
    out = findings(root, files, str(event.get("session_id") or ""))
    if not out:
        return ""
    return ("Before this commit, the checks the edit hooks run (seams, contracts, nodup) on the files it holds; a file "
            "changed outside Write/Edit wasn't checked when it changed:\n" + "\n".join(out) +
            "\nMake the move now (call the owner, reuse the function), or say in the commit message why not; then "
            "run the commit again (each finding is said once).")


def main() -> int:
    if os.environ.get("SEAMS_HOOK_OFF"):
        return 0
    try:
        reason = check(json.load(sys.stdin))
    except Exception:  # noqa: BLE001  a hook bug must never stop a commit
        return 0
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
