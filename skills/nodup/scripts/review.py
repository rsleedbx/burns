"""review: the pull requests merged lately, checked for code like existing code (the daily review).

    nodup.py review [--since 1d] [--repo <name>]... [--out <md>] [--no-judge]

For each repo (--repo, else repos.json "review": [names], else every repo in repos.json with a GitHub remote), the
PRs merged in the window (gh, run in the checkout). For each code file a PR changed (tests left out), the functions
it added, checked as the edit hook checks an edit (dup_guard.matches: the rule, the judge when on, by meaning;
--no-judge: the rule only, seconds instead of minutes); vendored copies left out (`vendor status` says their drift); the
known duplicate clusters of the touched files (the backlog of `nodup.py report`); and the second ways of a toolbox
job in those repos (reuse's toolbox.py). Writes ~/.claude/reuse-first/reports/review-<date>.md (or --out) and prints
it. Exit 1 when a repo's PRs couldn't be listed or a merge commit couldn't be read: a failure never reads as "nothing
found".
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
import backlog  # noqa: E402
import dup_guard  # noqa: E402
import reuse_index as ri  # noqa: E402
import toolbox  # noqa: E402
from seams_hook import committed  # noqa: E402  (a file at a ref)


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


def on_github(root: Path) -> bool:
    return "github.com" in git(root, "remote", "get-url", "origin").stdout


def targets(names: list[str] | None) -> tuple[dict[str, Path], list[str]]:
    """The repos to review ({name: checkout}) and the lines for the ones asked for that aren't checked out."""
    known = ri.repo_targets()
    asked = names or ri.load_config().get("review")
    if asked:
        found = {n: known[n] for n in asked if n in known and known[n].is_dir()}
        return found, [f"- {n}: not checked out here (repos.json)" for n in asked if n not in found]
    return {n: r for n, r in known.items() if r.is_dir() and on_github(r)}, []


def merged_prs(root: Path, after: str) -> list[dict[str, Any]]:
    """The PRs merged on or after the date, from the checkout's GitHub repo. Raises RuntimeError when gh fails."""
    res = subprocess.run(["gh", "pr", "list", "--state", "merged", "--search", f"merged:>={after}", "--json",
                          "number,title,mergeCommit", "--limit", "100"], cwd=root, capture_output=True,
                         text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or "gh pr list failed").strip()[:300])
    return json.loads(res.stdout or "[]")


def changed(root: Path, commit: str) -> tuple[list[str], dict[str, str]] | None:
    """The paths the merge changed (a renamed file under its new path) and {new path: old path} of the renames;
    None when git can't diff it (its parent isn't here: a shallow clone, a root commit)."""
    res = git(root, "diff", "-M", "--name-status", f"{commit}^1", commit)
    if res.returncode != 0:
        return None
    rels, renamed = [], {}
    for ln in res.stdout.splitlines():
        parts = ln.split("\t")
        if parts[0].startswith("R") and len(parts) == 3:
            renamed[parts[2]] = parts[1]
        if len(parts) >= 2:
            rels.append(parts[-1])
    return rels, renamed


def check_pr(repo: str, root: Path, pr: dict[str, Any], use_judge: bool = True) -> tuple[list[str], bool]:
    """The PR's section of the review and whether it was read (False: the merge commit isn't here)."""
    commit = (pr.get("mergeCommit") or {}).get("oid", "")
    head = [f"## {repo} #{pr['number']}: {pr['title']}", ""]
    if not commit:
        return head + ["- no merge commit", ""], False
    diff = changed(root, commit) if git(root, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0 else None
    if diff is None:
        return head + [f"- could not diff {commit[:8]} with its parent (git fetch in {root}): not checked", ""], False
    rels, renamed = diff
    try:   # the vendored copies as the merge recorded them (the checkout may be on another branch)
        vendored = {c["dest"] for c in json.loads(committed(root, ".vendored.json", commit) or "{}").get("copies", [])}
    except (ValueError, KeyError, TypeError):
        vendored = set()
    # the PR's code files as merged: the checkout may be behind or on another branch, so its index rows of these
    # files are the old code (a function the PR moved would match its own old place)
    merged = {r: committed(root, r, commit) for r in rels if Path(r).suffix in ri.CODE_EXT or ri.is_code(root / r)}
    code = [r for r in merged if not ri.is_test(r) and r not in vendored]
    merged.update({old: "" for old in renamed.values()})   # a renamed file's old path is gone
    lines, added = [], 0
    for rel in code:
        new = merged[rel]
        if not new:
            continue   # deleted by the PR
        old = committed(root, renamed.get(rel, rel), f"{commit}^1")
        added += len(ri.added_functions(old, new, rel))
        lines += dup_guard.matches(root, rel, root / rel, old, new, use_judge, overlay=merged)[0]
    known: dict[tuple[str, str], str] = {}   # one line per cluster, though several touched files are in it
    for rel in rels:
        for c in backlog.reminders(repo, rel):
            k = c["keep"]
            known.setdefault((k["path"], k["name"]), f"- known duplicates in {rel}: keep `{k['name']}` "
                             f"({k['path']}:{k['line']}), {len(c['members']) - 1} copies")
    lines += known.values()
    tail = f"- {added} new function(s) in {len(code)} code file(s)" + ("; like existing code: above" if lines else "")
    return head + lines + [tail, ""], True


def second_ways(repos: list[str]) -> list[str]:
    out = []
    for box in toolbox.toolboxes(repos):
        if box["error"]:
            out.append(f"- {box['error']}")
            continue
        for r in toolbox.counts(box):
            for name, files in r["also"].items():
                if files:
                    out.append(f"- {r['job']}: default {r['default']}; {name} in {len(files)} file(s): "
                               + ", ".join(files[:6]) + (" ..." if len(files) > 6 else ""))
    return out


def run(since: str, names: list[str] | None, out: Path | None, use_judge: bool = True) -> int:
    days = int(since.rstrip("d"))
    after = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    repos, missing = targets(names)
    lines = [f"# Reuse review: PRs merged in the last {since} ({dt.date.today()})", ""] + missing + \
        ([""] if missing else [])
    failed = bool(missing)
    for repo, root in repos.items():
        try:
            prs = merged_prs(root, after)
        except RuntimeError as e:
            lines += [f"## {repo}: could not list merged PRs", "", f"gh: {e}", ""]
            failed = True
            continue
        if prs:
            git(root, "fetch", "-q", "origin")
        for pr in prs:
            section, ok = check_pr(repo, root, pr, use_judge)
            lines += section
            failed |= not ok
        if not prs:
            lines += [f"## {repo}: no PRs merged", ""]
    lines += ["## Second ways of a toolbox job (whole repos)", ""] + (second_ways(list(repos)) or ["- none"])
    text = "\n".join(lines) + "\n"
    dest = out or ri.HOME / "reports" / f"review-{dt.date.today()}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text)
    print(text + f"\n(saved {dest})")
    return 1 if failed else 0
