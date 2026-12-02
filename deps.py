#!/usr/bin/env python3
"""Set up the repos a repo needs: clone each missing one, fast-forward it when that is safe, run its setup.

    python3 deps.py                  # the repo you are in: its deps.json
    python3 deps.py ~/src/a ~/src/b  # several repos; a repo both need is set up once
    python3 deps.py --check          # report only: clones, branches, each repo's check command; changes nothing
    python3 deps.py --all            # optional repos too
    python3 deps.py --no-setup       # clone and update only

deps.json at a repo's top:

    {"repos": [{"name": "burns", "remote": "https://github.com/<owner>/burns.git",
                "path": "~/github/burns", "env": "BURNS_HOME",
                "setup": ["{python}", "install.py"], "check": ["{python}", "install.py", "--check"]}],
     "setup": ["{python}", "-m", "pip", "install", "-e", "."]}

Per repo: name (required); remote (a URL, or owner/repo on GitHub); branch (main); path (~/github/<name>; ~ and
$VARS expanded), overridden by the variable named in env; setup and check, commands run in that repo ({python} is
the interpreter running this script, {path:<name>} another repo's folder); optional (cloned only with --all).
Without setup/check there, the repo's own deps.json top-level setup/check is used (so naming a repo is enough when
it says how it is set up); a repo's top-level setup runs after the setups of the repos it needs. A cloned repo's own deps.json is read too, so a repo's
needs come with it; each repo is set up after the repos it needs. Every command gets each repo's env variable set
to its folder.

An existing checkout is fetched; it is fast-forwarded only when it is on its branch with no changed tracked files
and no commits of its own. Anything else is reported and left as it is. Standard library only (3.9+), so it runs
right after a clone, before any venv exists.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

MANIFEST = "deps.json"


def git(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], check=False, capture_output=True, text=True)


def top(folder: Path) -> Path:
    r = git(folder, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()) if r.returncode == 0 else folder.resolve()


def read_manifest(repo: Path) -> dict:
    f = repo / MANIFEST
    if not f.is_file():
        return {}
    data = json.loads(f.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("repos", []), list):
        raise ValueError(f"{f}: expected an object with a 'repos' list")
    return data


def remote_url(remote: str) -> str:
    if "://" in remote or remote.startswith(("git@", "/", ".")):
        return remote
    return f"https://github.com/{remote}.git"   # owner/repo


def dep_path(dep: dict, env: dict) -> Path:
    if dep.get("env") and env.get(dep["env"]):
        return Path(os.path.expanduser(env[dep["env"]]))
    raw = dep.get("path") or f"~/github/{dep['name']}"
    return Path(os.path.expanduser(os.path.expandvars(raw)))


def fill(cmd: list, paths: dict[str, Path]) -> list[str]:
    out = []
    for part in cmd:
        part = str(part).replace("{python}", sys.executable)
        for name, p in paths.items():
            part = part.replace(f"{{path:{name}}}", str(p))
        out.append(part)
    return out


class Run:
    def __init__(self, check: bool, setup: bool, all_: bool, env: dict | None = None):
        self.check, self.setup, self.all = check, setup, all_
        self.env = dict(os.environ if env is None else env)
        self.paths: dict[str, Path] = {}    # name -> folder, every repo seen
        self.specs: dict[str, dict] = {}
        self.order: list[tuple[str, Path, dict]] = []   # (name, folder, spec) to set up, needs first
        self.bad = 0

    def say(self, mark: str, name: str, text: str) -> None:
        self.bad += mark == "✗"
        print(f"  {mark} {name}: {text}", flush=True)

    # --- clone and update ------------------------------------------------------------------------------------------
    def fetch(self, dep: dict) -> Path | None:
        name, path = dep["name"], dep_path(dep, self.env)
        branch = dep.get("branch", "main")
        if not (path / ".git").exists():
            if dep.get("optional") and not self.all:
                self.say("-", name, f"not cloned (optional; --all clones it to {path})")
                return None
            if path.exists():
                self.say("✗", name, f"{path} exists but isn't a git checkout; move it aside and run this again")
                return None
            if self.check:
                self.say("✗", name, f"not cloned ({path})")
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["git", "clone", "-q", "-b", branch, remote_url(dep["remote"]), str(path)],
                               check=False, capture_output=True, text=True)
            if r.returncode:
                self.say("✗", name, f"clone of {dep['remote']} failed (access to it?): {r.stderr.strip()[-200:]}")
                return None
            self.say("+", name, f"cloned to {path} ({branch})")
            return path
        self.update(name, path, branch)
        return path

    def update(self, name: str, path: Path, branch: str) -> None:
        if not self.check and git(path, "fetch", "-q", "origin").returncode:
            self.say("!", name, "fetch failed; left as is")
            return
        cur = git(path, "branch", "--show-current").stdout.strip()
        dirty = [line for line in git(path, "status", "--porcelain", "--untracked-files=no").stdout.splitlines() if line]
        up = git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").stdout.strip()
        if cur != branch or dirty or not up:
            why = [f"on {cur or 'a detached HEAD'}, not {branch}"] if cur != branch else []
            why += [f"{len(dirty)} changed file(s)"] if dirty else []
            why += [] if up or cur != branch else ["no upstream branch"]
            self.say("!", name, f"{'; '.join(why)}; left as is ({path})")
            return
        ahead, behind = (int(n) for n in git(path, "rev-list", "--left-right", "--count", f"HEAD...{up}").stdout.split())
        if ahead:
            self.say("!", name, f"{branch} is {ahead} commit(s) ahead of {up}, {behind} behind; left as is")
        elif behind and self.check:
            self.say("!", name, f"{branch}, {behind} commit(s) behind {up} (as of the last fetch)")
        elif behind:
            r = git(path, "merge", "-q", "--ff-only", up)
            self.say("✓" if r.returncode == 0 else "✗", name,
                     f"{branch}, fast-forwarded {behind} commit(s)" if r.returncode == 0 else r.stderr.strip())
        else:
            self.say("✓", name, f"{branch}, up to date")

    # --- the graph -------------------------------------------------------------------------------------------------
    def visit(self, name: str, path: Path, spec: dict, stack: tuple[str, ...]) -> None:
        """Set up what `path` needs, then queue `path` itself."""
        for dep in read_manifest(path).get("repos", []):
            dname = dep.get("name")
            if not dname or not dep.get("remote"):
                self.say("✗", name, f"{MANIFEST}: a repo needs 'name' and 'remote': {dep}")
                continue
            if dname in stack:
                self.say("!", dname, f"needed in a loop ({' -> '.join((*stack, dname))}); set up once")
                continue
            if dname in self.paths:
                known = self.specs.get(dname)   # none for a repo given on the command line
                if known and remote_url(dep["remote"]) != remote_url(known["remote"]):
                    self.say("!", dname, f"{name} names another remote ({dep['remote']}); using "
                                         f"{known['remote']}")
                continue
            self.specs[dname] = dep
            folder = self.fetch(dep)
            if folder is None:
                continue
            self.paths[dname] = folder
            if dep.get("env"):
                self.env[dep["env"]] = str(folder)
            self.visit(dname, folder, dep, (*stack, dname))
        self.order.append((name, path, spec))

    def run_setup(self, name: str, path: Path, spec: dict) -> None:
        own = read_manifest(path)   # the repo's own setup, unless the repo naming it gives one
        cmd = (spec.get("check") if self.check else spec.get("setup")) or \
              (own.get("check") if self.check else own.get("setup"))
        if not cmd:
            return
        print(f"{'Check' if self.check else 'Setup'} {name}: {' '.join(map(str, cmd))}", flush=True)
        r = subprocess.run(fill(cmd, self.paths), check=False, cwd=path, env=self.env)
        if r.returncode:
            self.say("✗", name, f"{'check' if self.check else 'setup'} exited {r.returncode}")

    def main(self, repos: list[Path]) -> int:
        print("Repositories", flush=True)
        for repo in repos:
            name = repo.name
            self.paths.setdefault(name, repo)
            self.visit(name, repo, {}, (name,))
        if self.setup or self.check:
            done = set()
            for name, path, spec in self.order:
                if name not in done:
                    done.add(name)
                    self.run_setup(name, path, spec)
        return 1 if self.bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repos", nargs="*", type=Path, help="repos to set up (default: the one you are in)")
    ap.add_argument("--check", action="store_true", help="report only, change nothing")
    ap.add_argument("--all", action="store_true", help="optional repos too")
    ap.add_argument("--no-setup", action="store_true", help="clone and update only")
    a = ap.parse_args(argv)
    repos = [top(p.expanduser()) for p in (a.repos or [Path.cwd()])]
    try:
        return Run(a.check, not a.no_setup, a.all).main(repos)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
