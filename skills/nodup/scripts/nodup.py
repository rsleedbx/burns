"""nodup: no duplicate code. The hook (dup_guard.py) asks before an edit that adds code like existing code; this is
the rest: the duplicate backlog of a repo, copied blocks, approved duplicates, and skills that repeat each other.

    nodup.py report [--repo <name>] [--root <dir>] [--source <text>] [--out <md>] [--no-judge] [--no-jscpd]
                    [--with <other repo folder>]...
                                               # the repo's judged duplicate clusters as markdown; saves the
                                               # backlog the hook reminds from (--root: index that checkout);
                                               # then the blocks copied as is (jscpd, needs Node: asks first)
    nodup.py dups [--repo <name>] [--judge]    # alike functions across files; --judge: ai_decide sorts them
                                               # duplicate/overlap/different
    nodup.py similar <file>                    # functions in <file> that look like code elsewhere
    nodup.py approved [--since 7d]             # duplicates you approved, with their reasons
    nodup.py review [--since 1d] [--repo <name>]... [--out <md>] [--no-judge]
                                               # PRs merged lately: new code like existing code, known
                                               # duplicates in the files they touched, toolbox second ways
    nodup.py skills [--repo <name>]            # skills that do the same job or part of it (judged)

Standard library only (jscpd through npx for copied blocks; gh for review). Reads the reuse skill's index.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "reuse" / "scripts"))   # the index (reuse)
import backlog  # noqa: E402
import copied_blocks  # noqa: E402
import judge  # noqa: E402
import reuse_index as ri  # noqa: E402
import review  # noqa: E402


def here_root() -> Path:
    root = ri.repo_root(Path.cwd())
    if root is None:
        raise SystemExit("run this inside a git repo")
    return root


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sk = sub.add_parser("skills")
    sk.add_argument("--repo")
    s = sub.add_parser("similar")
    s.add_argument("file")
    d = sub.add_parser("dups")
    d.add_argument("--repo")
    d.add_argument("--judge", action="store_true")
    rp = sub.add_parser("report")
    rp.add_argument("--repo", help="default: the repo of the current directory")
    rp.add_argument("--root")
    rp.add_argument("--source")
    rp.add_argument("--out")
    rp.add_argument("--no-judge", action="store_true")
    rp.add_argument("--no-jscpd", action="store_true", help="leave out the copied blocks (jscpd, needs Node)")
    rp.add_argument("--with", dest="with_", action="append", default=[], metavar="PATH",
                    help="also the blocks copied between this repo and PATH (a folder of another repo; repeatable)")
    ap_ = sub.add_parser("approved")
    ap_.add_argument("--since", default="30d")
    rv = sub.add_parser("review")
    rv.add_argument("--since", default="1d")
    rv.add_argument("--repo", action="append", help="this repo only (repeatable; default: repos.json review)")
    rv.add_argument("--out")
    rv.add_argument("--no-judge", action="store_true", help="the rule's matches only: seconds, not minutes")
    a = ap.parse_args()
    if a.cmd == "review":
        return review.run(a.since, a.repo, Path(a.out).expanduser() if a.out else None, not a.no_judge)

    data = ri.load() or ri.build([r for r in [ri.repo_root(Path.cwd())] if r])
    rows = ri.all_rows(data)
    idf = ri.idf_table(rows)
    if a.cmd == "similar":
        p = Path(a.file).resolve()
        root = ri.repo_root(p)
        rel = str(p.relative_to(root)) if root else p.name
        for fn in ri.functions(p.read_text(errors="replace"), rel):
            if fn["lines"] < ri.MIN_LINES:
                continue
            for score, r, why in ri.similar(fn["name"], fn["body"], rows, skip=(str(root), rel), idf=idf):
                print(f"{fn['name']} ({rel}:{fn['line']}) {score:.0%} [{why}] "
                      f"{r['repo']}:{r['path']}:{r['line']} {r['name']}")
        return 0
    if a.cmd == "skills":
        skills = ri.all_rows(data, "skill")
        pairs, seen = [], set()
        for r in skills:
            if a.repo and r["repo"] != a.repo:
                continue
            for sim, s2 in ri.similar_skills(r["name"], r["doc"], skills, skip=(r["root"], r["path"])):
                k = tuple(sorted([(r["repo"], r["path"]), (s2["repo"], s2["path"])]))
                if k not in seen:
                    seen.add(k)
                    pairs.append((r, s2))
        verdicts = judge.judge_many([(judge.skill_text(x), judge.skill_text(y)) for x, y in pairs], workers=8,
                                    kind="skill")
        n = 0
        for (x, y), v in sorted(zip(pairs, verdicts), key=lambda t: -(t[1]["duplicate"] + t[1]["overlap"]) if t[1] else 0):
            if judge.skill_asks(v):
                n += 1
                print(f"{v['choice']} dup {v['duplicate']:.0%} overlap {v['overlap']:.0%}  "  # type: ignore[index]
                      f"{x['repo']}:{x['path']} {x['name']}  ~  {y['repo']}:{y['path']} {y['name']}")
        print(f"# {len(skills)} skills, {len(pairs)} candidate pairs, {n} the same job or part of it", file=sys.stderr)
        return 0
    if a.cmd == "dups":
        rows = ri.one_per_clone(data, rows)   # a worktree's copy of a function is the same code, not a copy
        found = backlog.pairs(rows, idf, a.repo)
        verdicts = backlog.judged(found, a.judge)
        counts: dict[str, int] = {}
        for (got, r, s), v in zip(found, verdicts):
            tag = f" judged {v['choice']} {v['duplicate']:.0%}" if v else (" judge: no answer" if a.judge else "")
            counts[v["choice"] if v else "unjudged"] = counts.get(v["choice"] if v else "unjudged", 0) + 1
            print(f"{got[0]:.0%} [{got[1]}]{tag} {r['repo']}:{r['path']}:{r['line']} {r['name']}  ~  "
                  f"{s['repo']}:{s['path']}:{s['line']} {s['name']}")
        print(f"# {len(found)} pairs: " + ", ".join(f"{k} {n}" for k, n in sorted(counts.items())), file=sys.stderr)
        return 0
    if a.cmd == "report":
        if not a.repo:
            here = here_root()
            a.repo = ri.remember_repo(here) or ri.repo_name(here)
            if str(here) not in data["repos"] and not a.root:
                a.root = str(here)
        if a.root:
            root = Path(a.root).expanduser().resolve()
            rows = [r for r in rows if r["repo"] != a.repo] + ri.index_repo(a.repo, root)
            idf = ri.idf_table(rows)
        rows = ri.one_per_clone(data, rows)   # a worktree's copy of a function is the same code, not a copy
        found = backlog.pairs(rows, idf, a.repo)
        verdicts = backlog.judged(found, not a.no_judge)
        counts = {}
        for v in verdicts:
            counts[v["choice"] if v else "unjudged"] = counts.get(v["choice"] if v else "unjudged", 0) + 1
        cl = backlog.clusters(found, verdicts)
        root_seams = Path(a.root).expanduser().resolve() if a.root else next(
            (Path(r) for r, v in data["repos"].items() if v["name"] == a.repo), None)
        placed = backlog.place_with_seams(cl, root_seams, a.repo) if root_seams and root_seams.is_dir() else 0
        meta = {"built": ri.now(), "source": a.source or (a.root or "the indexed checkout")}
        info_only = a.repo in (ri.load_config().get("info_only") or [])
        out = Path(a.out).expanduser() if a.out else ri.HOME / "reports" / f"{a.repo}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        md = backlog.render(a.repo, cl, counts, meta, info_only)
        if root_seams and root_seams.is_dir():   # the structure trend: seams' numbers, report over report
            md += "\n" + backlog.structure(root_seams, a.repo, meta, ri.HOME / "reports" / f"{a.repo}.seams.jsonl")
        if not a.no_jscpd:
            root_dir = Path(a.root).expanduser().resolve() if a.root else next(
                (Path(r) for r, v in data["repos"].items() if v["name"] == a.repo), None)
            if root_dir:
                clones, why = copied_blocks.run(root_dir, copied_blocks.ignore_globs(ri.load_config(), a.repo))
                md += "\n" + copied_blocks.render(clones, why)
                if why:
                    print(f"copied blocks: {why}", file=sys.stderr)
                if a.with_ and not why:
                    def label(p: Path) -> str:
                        other = ri.repo_root(p)
                        return f"{ri.repo_name(other)}:{p.resolve().relative_to(other)}" if other else str(p)
                    across, why2 = copied_blocks.run(root_dir, copied_blocks.ignore_globs(ri.load_config(), a.repo),
                                                     others=[Path(w).expanduser() for w in a.with_], label=label)
                    md += "\n" + copied_blocks.render(across, why2, title="Copied from other repos (jscpd, --with)")
        out.write_text(md)
        backlog.save(a.repo, cl, meta)
        kinds = Counter(c["kind"] for c in cl for _ in c["members"][1:])
        print(f"{out}: {len(cl)} clusters ({placed} placed by seams), {sum(kinds.values())} removable copies ("
              + ", ".join(f"{k} {kinds[k]}" for k in backlog.KINDS) + f"); {len(found)} pairs: "
              + ", ".join(f"{k} {n}" for k, n in sorted(counts.items())))
        return 0
    if a.cmd == "approved":
        days = int(a.since.rstrip("d"))
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        f = ri.CACHE / "approved.jsonl"
        for line in f.read_text().splitlines() if f.exists() else []:
            rec = json.loads(line)
            if rec["approved_at"] >= cut:
                print(f"{rec['approved_at']} {rec['file']}\n{rec['reason']}\n")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
