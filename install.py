#!/usr/bin/env python3
"""Install the BURNS code tools for Claude Code from this checkout.

    python3 install.py            # link the skills into ~/.claude/skills, add the hooks, make repos.json
    python3 install.py --check    # say what is installed and what isn't; changes nothing
    python3 install.py --replace  # an existing ~/.claude/skills/<name> folder is moved to a backup, then linked
    python3 install.py --repo app=~/src/app   # also list a repo in repos.json (repeatable; a listed name is kept)

Each skill folder in skills/ (and CODE-TOOLS.md) becomes a symlink in ~/.claude/skills, so a `git pull` here
updates every session. The hooks go into ~/.claude/settings.json (a copy of the old file is kept next to it) and run
the scripts through those links with `python3 -I`: the hook scripts use only the standard library (3.9+). It also
sets REUSE_FIRST_GLOBAL=1 there, so a repo's own reuse hook stays silent and each edit is checked once.
Your data stays in ~/.claude/reuse-first (repos.json, made from repos.example.json when missing) and ~/.cache.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
CLAUDE = Path.home() / ".claude"
SKILLS = CLAUDE / "skills"
SETTINGS = CLAUDE / "settings.json"
DATA = CLAUDE / "reuse-first"
EDITS = "Write|Edit|MultiEdit"
# (event, matcher, script under ~/.claude/skills, argument, timeout, status message)
HOOKS = [
    ("PreToolUse", EDITS, "nodup/scripts/dup_guard.py", "pre", 30, "Looking for code this duplicates"),
    ("PreToolUse", "Bash", "seams/scripts/commit_check.py", "", 180, ""),
    ("PostToolUse", EDITS, "nodup/scripts/dup_guard.py", "post", 30, ""),
    ("PostToolUse", EDITS, "seams/scripts/seams_hook.py", "", 30, "Checking where the code belongs"),
]
# A repo's own reuse hook (a vendored repo_reuse_hook) stays silent when this is set: nodup checks each edit instead.
ENV = {"REUSE_FIRST_GLOBAL": "1"}


def links() -> list[tuple[Path, Path]]:
    """(link in ~/.claude/skills, its target here) for each skill and the overview."""
    out = [(SKILLS / d.name, d) for d in sorted((REPO / "skills").iterdir()) if (d / "SKILL.md").is_file()]
    return out + [(SKILLS / "CODE-TOOLS.md", REPO / "CODE-TOOLS.md")]


def command(script: str, arg: str) -> str:
    return f"python3 -I ~/.claude/skills/{script}" + (f" {arg}" if arg else "")


def has_hook(settings: dict, event: str, cmd: str) -> bool:
    return any(h.get("command") == cmd for m in settings.get("hooks", {}).get(event, []) for h in m.get("hooks", []))


def link_state(link: Path, target: Path) -> str:
    if link.is_symlink():
        return "ok" if link.resolve() == target.resolve() else f"links elsewhere ({link.resolve()})"
    return "a folder or file, not a link" if link.exists() else "missing"


def check() -> int:
    bad = 0
    for link, target in links():
        state = link_state(link, target)
        bad += state != "ok"
        print(f"{'ok ' if state == 'ok' else 'NO '} {link}: {state}")
    settings = read_settings()
    for event, _, script, arg, _, _ in HOOKS:
        ok = has_hook(settings, event, command(script, arg))
        bad += not ok
        print(f"{'ok ' if ok else 'NO '} hook {event} {command(script, arg)}")
    for k, v in ENV.items():
        ok = settings.get("env", {}).get(k) == v
        bad += not ok
        print(f"{'ok ' if ok else 'NO '} env {k}={v}")
    ok = (DATA / "repos.json").is_file()
    bad += not ok
    print(f"{'ok ' if ok else 'NO '} {DATA / 'repos.json'}")
    return 1 if bad else 0


def read_settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text())
    except FileNotFoundError:
        return {}


def add_repos(pairs: list[str]) -> int:
    """List each NAME=PATH in repos.json's repos, unless NAME is there already. Returns how many were added."""
    f = DATA / "repos.json"
    data = json.loads(f.read_text())
    repos = data.setdefault("repos", {})
    added = 0
    for pair in pairs:
        name, sep, path = pair.partition("=")
        if not sep or not name or not path:
            raise SystemExit(f"--repo {pair!r}: expected NAME=PATH")
        if name in repos:
            continue
        p = Path(path).expanduser().resolve()
        home = Path.home().resolve()
        repos[name] = f"~/{p.relative_to(home)}" if p.is_relative_to(home) else str(p)
        added += 1
        print(f"listed {name} ({repos[name]}) in {f}")
    if added:
        f.write_text(json.dumps(data, indent=2) + "\n")
    return added


def install(replace: bool, repos: list[str] | None = None) -> int:
    SKILLS.mkdir(parents=True, exist_ok=True)
    backup = CLAUDE / f"skills-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    for link, target in links():
        state = link_state(link, target)
        if state == "ok":
            continue
        if link.exists() or link.is_symlink():
            if not replace:
                print(f"{link} is {state}; rerun with --replace to move it to {backup}", file=sys.stderr)
                return 1
            backup.mkdir(exist_ok=True)
            shutil.move(str(link), str(backup / link.name))
            print(f"moved {link} to {backup / link.name}")
        link.symlink_to(target)
        print(f"linked {link} -> {target}")
    settings = read_settings()
    added = 0
    for event, matcher, script, arg, timeout, status in HOOKS:
        cmd = command(script, arg)
        if has_hook(settings, event, cmd):
            continue
        hook = {"type": "command", "command": cmd, "timeout": timeout} | ({"statusMessage": status} if status else {})
        settings.setdefault("hooks", {}).setdefault(event, []).append({"matcher": matcher, "hooks": [hook]})
        added += 1
        print(f"added hook {event} {cmd}")
    for k, v in ENV.items():
        if settings.get("env", {}).get(k) != v:
            settings.setdefault("env", {})[k] = v
            added += 1
            print(f"set env {k}={v}")
    if added:
        if SETTINGS.exists():
            shutil.copy2(SETTINGS, SETTINGS.with_name(f"settings.json.{time.strftime('%Y%m%d-%H%M%S')}.bak"))
        SETTINGS.write_text(json.dumps(settings, indent=2) + "\n")
    if not (DATA / "repos.json").exists():
        DATA.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / "repos.example.json", DATA / "repos.json")
        print(f"made {DATA / 'repos.json'}: list your repos there")
    add_repos(repos or [])
    return check()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="report only")
    ap.add_argument("--replace", action="store_true", help="move existing skill folders to a backup, then link")
    ap.add_argument("--repo", action="append", default=[], metavar="NAME=PATH",
                    help="list a repo in repos.json (repeatable); a name already there is kept")
    a = ap.parse_args(argv)
    return check() if a.check else install(a.replace, a.repo)


if __name__ == "__main__":
    sys.exit(main())
