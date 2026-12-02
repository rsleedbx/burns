"""replay: what the seams nudge would have said at each past commit of a repo, to set its thresholds and check it.

    replay.py run <repo checkout> [--ref origin/main] [--max 300] [--min-other-files 1] [--out <jsonl>]
    replay.py score <jsonl> --report <nodup report.md> [--min-other-files 2]

run: in a scratch worktree (detached, removed after), for each commit on the ref's first-parent line (oldest first,
the last --max), it checks out the commit's parent and offers each changed code file (tests left out) at the
commit's version as an edit, as the hook would see it. Each line of the output is one edit: the commit, the file,
whether it added a function, and the nudge's findings, with every spread finding's other files (so one run scores
any --min-other-files at or above the one it ran with).

score: how often the nudge speaks (share of edits that add a function), and recall on known copies: for each copy in
a nodup report's clusters, the commit that added it, and whether the nudge at that commit flagged a spread that
names a file of an earlier copy of the same cluster.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "reuse" / "scripts"))   # the index (reuse)
import reuse_index as ri

import seams


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def _tracked_top(wt: Path, rel: str) -> bool:
    """Whether a file's top-level folder already holds tracked code (repo_scope covers it), else it's scanned alone."""
    return any(p.name == rel.split("/")[0] for p in seams.repo_scope(wt))


def run(repo: Path, ref: str, n: int, min_other: int, out: Path) -> int:
    commits = [c for c in git(repo, "rev-list", "--first-parent", "--reverse", ref).split()[-n:]
               if subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", c + "^"], capture_output=True,
                                 check=False).returncode == 0]   # the root commit has no parent to start from
    seams.SAVE = False   # one replay rescans hundreds of versions: keep them in memory, not in the hook's cache
    with tempfile.TemporaryDirectory() as tmp:
        wt = Path(tmp) / "wt"
        git(repo, "worktree", "add", "-q", "--detach", str(wt), commits[0] + "^")
        try:
            with out.open("w") as fh:
                for k, c in enumerate(commits, 1):
                    changed = [ln.split("\t") for ln in git(repo, "diff", "--name-status", "--no-renames", c + "^", c)
                               .splitlines()]
                    files = [f for st, f in changed if st in ("A", "M") and ri.is_code(Path(f)) and not ri.is_test(f)]
                    if not files:
                        continue
                    git(wt, "checkout", "-q", "-f", "--detach", c + "^")
                    git(wt, "clean", "-fdq")   # drop the files the last commit's replay wrote
                    for f in files:   # the commit's new files exist from the start (empty), so their module names
                        if not (wt / f).exists():   # are known to the first one written, as in a session
                            (wt / f).parent.mkdir(parents=True, exist_ok=True)
                            (wt / f).write_text("")
                    for f in files:   # one at a time, as a session writes them: each sees the ones before it
                        try:
                            new = git(repo, "show", f"{c}:{f}")
                        except subprocess.CalledProcessError:
                            continue
                        target = wt / f
                        old = target.read_text(errors="replace") if target.exists() else ""
                        added = bool(ri.added_functions(old, new, f))
                        if not target.exists():   # a new file: present (empty) so the scan reaches it
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text("")
                        paths = seams.repo_scope(wt) + ([target] if not _tracked_top(wt, f) else [])
                        got = seams.nudge(paths, target, new, min_other, before=seams.scan(paths))
                        target.write_text(new)
                        fh.write(json.dumps({"commit": c[:12], "file": f, "added": added, "findings": got}) + "\n")
                    print(f"{k}/{len(commits)} {c[:12]} {len(files)} files", file=sys.stderr)
        finally:
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], check=False,
                           capture_output=True)
    return 0


def clusters(report: Path) -> list[list[tuple[str, str]]]:
    """A nodup report's clusters: [(path, function)] per cluster, this repo's copies only (no `repo:` prefix)."""
    out, cur = [], None
    for ln in report.read_text().splitlines():
        if ln.startswith("## ") and re.match(r"## \d+\.", ln):
            cur = []
            out.append(cur)
        elif cur is not None and (m := re.match(r"- (?:\*\*keep\*\*|remove or call keep): `([^`]+)` in `([^`]+?):\d+`", ln)):
            if ":" not in m.group(2):
                cur.append((m.group(2), m.group(1)))
    return [c for c in out if len(c) > 1]


def score(rows: list[dict], report: Path, repo: Path, min_other: int) -> int:
    def kept(f: dict) -> bool:
        return f["kind"] != "spread" or len(f["others"]) >= min_other
    edits = [r for r in rows if r["added"]]
    spoke = [r for r in edits if any(kept(f) for f in r["findings"])]
    kinds = Counter(f["kind"] for r in edits for f in r["findings"] if kept(f))
    print(f"edits that add a function: {len(edits)}; the nudge spoke on {len(spoke)} "
          f"({len(spoke) / max(len(edits), 1):.0%}); findings: {dict(kinds)}")
    by = {(r["commit"], r["file"]): r for r in rows}
    seen = sorted({r["commit"] for r in rows})
    hits = total = 0
    for cl in clusters(report):
        firsts = []
        for path, fn in cl:   # the commit that added the copy, within the replayed range
            log = git(repo, "log", "--format=%h", "--abbrev=12", "--diff-filter=AM", "-S", f"{fn}(", "--reverse",
                      "--", path).split()
            c = next((x for x in log if x in seen), None)
            if c:
                firsts.append((c, path, fn))
        order = {c: k for k, c in enumerate(git(repo, "rev-list", "--reverse", "--abbrev-commit", "--abbrev=12",
                                                 "HEAD").split())}
        firsts.sort(key=lambda x: order.get(x[0], 0))
        for k, (c, path, fn) in enumerate(firsts):
            earlier = {p for _, p, _ in firsts[:k]} | {p for p, _ in cl if p != path}
            if k == 0 and not earlier:
                continue
            total += 1
            r = by.get((c, path))
            flagged = r and any(f["kind"] == "spread" and kept(f) and set(f["others"]) & earlier for f in r["findings"])
            hits += bool(flagged)
            print(f"{'flagged' if flagged else 'missed '} {c} {path}:{fn}")
    print(f"recall on copies added in the replayed range: {hits}/{total}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="replay.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("repo", type=Path)
    r.add_argument("--ref", default="origin/main")
    r.add_argument("--max", type=int, default=300)
    r.add_argument("--min-other-files", type=int, default=1)
    r.add_argument("--out", type=Path, default=Path("/tmp/seams-replay.jsonl"))
    s = sub.add_parser("score")
    s.add_argument("jsonl", type=Path)
    s.add_argument("--report", type=Path, required=True)
    s.add_argument("--repo", type=Path, required=True)
    s.add_argument("--min-other-files", type=int, default=seams.MIN_OTHER_FILES)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run(a.repo.expanduser().resolve(), a.ref, a.max, a.min_other_files, a.out)
    rows = [json.loads(ln) for ln in a.jsonl.read_text().splitlines() if ln.strip()]
    return score(rows, a.report.expanduser(), a.repo.expanduser().resolve(), a.min_other_files)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
