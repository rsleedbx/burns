"""The duplicate backlog of a repo: pairs, judged, grouped into clusters, a report, and reminders.

    pairs()     alike function pairs with at least one side in the repo (an inverted index on rare
                tokens, effects and names keeps this to candidates, not every pair)
    clusters()  pairs the judge calls duplicate, joined into groups (A~B, B~C -> A, B, C)
    keeper()    the copy to keep (a suggestion): one in a shared/lib folder, then one with a doc
                line, then the shortest path, then the longest body
    render()    the markdown report, biggest clusters first (the most copies removed per fix)
    save() / reminders()  ~/.cache/reuse-first/backlog.json; the PostToolUse hook names the clusters
                of a file just edited (any reported repo but "info_only" ones), so they're fixed
                as that code is worked on, not in one sweep.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import judge
import reuse_index as ri

BACKLOG = ri.CACHE / "backlog.json"
RARE_DF = 60      # tokens in at most this many functions are used to find candidates
SHARED_DIRS = {"shared", "lib", "libs", "common", "utils", "util", "core"}
MIGRATION = re.compile(r"(?:^|/)(?:migrations|alembic)/versions/")
# what a cluster is, in report order: the code to fold first, then what is rarely worth a change
KINDS = {"code": "Functions of 6 or more lines", "small": "Small functions (up to 5 lines)",
         "const": "Constants spelled in several files", "text": "SQL, YAML and Markdown (sections, keys, statements)",
         "migration": "Database migrations (left as they are: a migration is frozen once it has run)"}


def _member(r: ri.Row) -> dict[str, Any]:
    m = {"repo": r["repo"], "path": r["path"], "name": r["name"], "line": r["line"], "lines": r["lines"],
         "doc": r.get("doc", ""), "kind": r.get("kind", "function")}
    return {**m, "also": r["also"]} if r.get("also") else m


def pairs(rows: list[ri.Row], idf: dict[str, Any], repo: str | None = None) -> list[tuple[tuple[float, str], ri.Row, ri.Row]]:
    df = idf.get("\x00df") or {}
    t = ri.thresholds()
    post: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        keys = {x for x in r["tokens"] if df.get(x, 0) <= RARE_DF} | set(r.get("effects") or []) | {"\x00n" + r["name"]}
        for k in keys:
            post.setdefault(k, []).append(i)
    out, seen = [], set()
    for i, r in enumerate(rows):
        if repo and r["repo"] != repo:
            continue
        keys = {x for x in r["tokens"] if df.get(x, 0) <= RARE_DF} | set(r.get("effects") or []) | {"\x00n" + r["name"]}
        cand = {j for k in keys for j in post.get(k, ()) if j != i}
        toks, effs = set(r["tokens"]), set(r.get("effects") or [])
        for j in cand:
            s = rows[j]
            if (r["root"], r["path"]) == (s["root"], s["path"]):
                continue
            key = tuple(sorted([(r["repo"], r["path"], r["name"], r["line"]), (s["repo"], s["path"], s["name"], s["line"])]))
            if key in seen:
                continue
            seen.add(key)
            got = ri.pair_score(r["name"], toks, effs, s, idf, t, (r["lines"], s["lines"]))
            if got:
                out.append((got, r, s))
    return out


def judged(found: list[tuple[tuple[float, str], ri.Row, ri.Row]], use_judge: bool = True) -> list[dict[str, Any] | None]:
    if not use_judge:
        return [None] * len(found)
    return judge.judge_many([(judge.body_of(r), judge.body_of(s)) for _, r, s in found], workers=8)


def clusters(found: list[tuple[tuple[float, str], ri.Row, ri.Row]], verdicts: list[dict[str, Any] | None]
             ) -> list[dict[str, Any]]:
    """Groups of duplicates. Without a verdict (judge off or no answer) the rule's pair counts."""
    parent: dict[tuple, tuple] = {}
    rows: dict[tuple, ri.Row] = {}
    why: dict[tuple, list[str]] = {}

    def k(r: ri.Row) -> tuple:
        return (r["repo"], r["path"], r["name"], r["line"])

    def find(x: tuple) -> tuple:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (got, r, s), v in zip(found, verdicts):
        if v is not None and not judge.keeps(v):
            continue
        for x in (r, s):
            parent.setdefault(k(x), k(x))
            rows[k(x)] = x
        a, b = find(k(r)), find(k(s))
        if a != b:
            parent[a] = b
        note = f"{got[1]}" + (f", judged {v['duplicate']:.0%}" if v else "")
        why.setdefault(find(k(s)), []).append(note)
    groups: dict[tuple, list[ri.Row]] = {}
    for x in parent:
        groups.setdefault(find(x), []).append(rows[x])
    notes: dict[tuple, list[str]] = {}
    for x, ns in why.items():
        notes.setdefault(find(x), []).extend(ns)
    out = []
    for root, members in groups.items():
        members.sort(key=lambda r: (r["repo"], r["path"], r["line"]))
        keep = keeper(members)
        ms = [_member(r) for r in members]
        out.append({"members": ms, "keep": _member(keep), "kind": kind_of(ms),
                    "names": sorted({r["name"] for r in members}), "why": sorted(set(notes.get(root, [])))[:3]})
    order = list(KINDS)
    out.sort(key=lambda c: (order.index(c["kind"]), -len(c["members"]), c["names"]))
    return out


def kind_of(members: list[dict[str, Any]]) -> str:
    """What a cluster is (KINDS): migrations when every copy is in a migration folder; code when a copy is a
    function, small when none is over 5 lines; a constant; else text (SQL, YAML, Markdown sections)."""
    if all(MIGRATION.search(m["path"]) for m in members):
        return "migration"
    kinds = {m.get("kind", "function") for m in members}
    if "function" in kinds:
        return "code" if max(m["lines"] for m in members if m.get("kind", "function") == "function") > 5 else "small"
    return "const" if kinds == {"const"} else "text"


def _shared(r: dict[str, Any]) -> bool:
    parts = Path(r["path"]).parts
    return bool({p.lower() for p in parts[:-1]} & SHARED_DIRS) or "shared" in r["path"].lower()


def keeper(members: list[ri.Row]) -> ri.Row:
    return min(members, key=lambda r: (not _shared(r), not r.get("doc"), len(Path(r["path"]).parts), -r["lines"]))


def place_with_seams(cl: list[dict[str, Any]], root: Path, repo: str) -> int:
    """Ask seams where each cluster's job belongs: the outside things (APIs, commands, files, library operations) that
    two or more of its copies in this repo touch, and the file that owns them (seams.owner_of). The copy in that file
    becomes the one to keep; when no copy is there, the cluster says which function to call instead. Returns how many
    clusters seams placed; one it can't place keeps the rule's keeper."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
    import seams
    rows = seams.scan(seams.repo_scope(root))
    by = {(r["file"], r["name"]): r for r in rows}
    placed = 0
    for c in cl:
        mine = [by.get((m["path"], m["name"])) for m in c["members"] if m["repo"] == repo]
        mine = [r for r in mine if r]
        seen = Counter(t for r in mine for t in r["touches"] if not t.startswith("mod:"))
        things = {t for t, n in seen.items() if n >= 2}
        if len(mine) < 2 or not things or all(t.startswith("cmd:") and " " not in t for t in things):
            continue   # nothing shared, or only a CLI's name (cmd:databricks): too coarse to say which function
        owner, fns = seams.owner_of(rows, things)
        if not owner:
            continue
        placed += 1
        here = [m for m in c["members"] if m["repo"] == repo and m["path"] == owner]
        if here:
            c["keep"] = here[0]
        c["seams"] = {"things": sorted(things)[:4], "owner": owner, "functions": fns, "in_cluster": bool(here)}
    return placed


def structure(root: Path, repo: str, meta: dict[str, str], history: Path) -> str:
    """The report's structure section: seams' four numbers for this checkout, and the change since the last report
    (kept in history, one line per report)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
    import seams
    rows = seams.scan(seams.repo_scope(root))
    now = seams.counts(rows, seams.groups(rows))
    past = [json.loads(ln) for ln in history.read_text().splitlines() if ln.strip()] if history.exists() else []
    last = past[-1] if past else None
    names = {"spread": "concerns spread over files", "mixed": "mixed functions",
             "scripts": "scripts doing several jobs at top level", "cycles": "cycles between groups"}
    lines = ["## Structure (seams)", "",
             "Lower is cleaner: each concern in one module the others call. "
             + (f"Change since the last report ({last['built'][:10]})." if last else "First report: no change yet."),
             "", "| | now | change |", "|---|---|---|"]
    for k, label in names.items():
        d = now[k] - last[k] if last else 0
        lines.append(f"| {label} | {now[k]} | {'' if not last else ('+' if d > 0 else '') + str(d) if d else '='} |")
    lines.append(f"\n{now['functions']} functions read. `seams.py <folders>` lists each one.\n")
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a") as fh:
        fh.write(json.dumps({"built": meta["built"], "source": meta["source"], **now}) + "\n")
    return "\n".join(lines)


def render(repo: str, cl: list[dict[str, Any]], counts: dict[str, int], meta: dict[str, str], info_only: bool) -> str:
    by_kind = {k: [c for c in cl if c.get("kind", "code") == k] for k in KINDS}

    def copies(cs: list[dict[str, Any]]) -> int:   # every copy, the kept one included
        return sum(len(c["members"]) for c in cs)

    def gone(cs: list[dict[str, Any]]) -> int:     # the copies that could go: all but the kept one per cluster
        return copies(cs) - len(cs)
    code, small = by_kind["code"], by_kind["small"]
    pairs = sum(len(c["members"]) == 2 for c in code)
    head = (f"**{copies(code)} copies in {len(code)} clusters of functions of 6 or more lines, {gone(code)} of which "
            f"could go** (one copy per cluster stays; the backlog to fold; {pairs} of the {len(code)} are pairs), "
            f"and {copies(small)} copies in {len(small)} clusters of small functions ({gone(small)} could go). "
            "Also could go: " + ", ".join(f"{gone(by_kind[k])} {w}" for k, w in
                                          (("const", "constants"), ("text", "SQL, YAML or Markdown sections"),
                                           ("migration", "in migrations (frozen; not to change)")))
            + f". All: {len(cl)} clusters, {copies(cl)} copies, {gone(cl)} could go.")
    lines = [f"# Duplicate code in {repo}", "",
             f"Built {meta['built']} from {meta['source']} by `nodup.py report` (nodup skill). "
             f"Pairs found by the token-and-effect rule: {sum(counts.values())}; the ai_decide judge called "
             + ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
             + ". Clusters below hold the duplicates only (overlap and different are left out).", "",
             head, "", "| | clusters | copies | could go |", "|---|---|---|---|"]
    lines += [f"| {label} | {len(by_kind[k])} | {copies(by_kind[k])} | {gone(by_kind[k])} |"
              for k, label in KINDS.items()] + [""]
    lines += (["Information only: this repo isn't yours to change, so the hook doesn't remind you about these.", ""]
              if info_only else
              ["Fix as you go: when you edit a file in one of these clusters, the nodup hook names the "
               "cluster, so it gets fixed with that change rather than in one sweep. \"Keep\" is where seams "
               "says the job belongs (the file that owns what the copies touch), else a shared or lib folder, a doc "
               "line, the shortest path; the others call it or are removed.", ""])
    shown = None
    for i, c in enumerate(cl, 1):
        kind = c.get("kind", "code")
        if kind != shown:
            shown = kind
            lines += [(f"# {KINDS[kind]}: {len(by_kind[kind])} clusters, {copies(by_kind[kind])} copies, "
                       f"{gone(by_kind[kind])} could go"), ""]
        keep = c["keep"]
        cross = sorted({m["repo"] for m in c["members"]} - {repo})
        lines.append(f"## {i}. `{'`, `'.join(c['names'][:4])}` ({len(c['members'])} copies"
                     + (f", also in {', '.join(cross)}" if cross else "") + ")")
        lines.append("")
        if keep.get("doc"):
            lines.append(f"{keep['doc']}")
            lines.append("")
        for m in c["members"]:
            mark = "**keep**" if m == keep else "remove or call keep"
            where = f"{m['path']}:{m['line']}" if m["repo"] == repo else f"{m['repo']}:{m['path']}:{m['line']}"
            also = f" (also on {', '.join(m['also'])})" if m.get("also") else ""
            lines.append(f"- {mark}: `{m['name']}` in `{where}` ({m['lines']} lines){also}")
        sm = c.get("seams")
        if sm:
            fns = f" ({', '.join(sm['functions'])})" if sm["functions"] else ""
            lines.append(f"- where it belongs (seams): `{sm['owner']}`{fns} owns {', '.join(sm['things'])}"
                         + ("" if sm["in_cluster"] else ": none of the copies is there, so call that instead of "
                            "keeping one, or move the kept copy into it"))
        if keep["repo"] != repo and any(m["repo"] == repo for m in c["members"]):
            lines.append(f"- the kept copy is in {keep['repo']}, which this repo doesn't import: make it a shared "
                         "unit (`reuse.py vendor register <unit> <its file>`) and take a copy here "
                         "(`vendor add <unit> --dest <dir>`), or keep the copy of this repo's own shared module")
        elif not _shared(keep) and kind in ("code", "small", "const"):
            lines.append("- no copy is in a shared module yet: move the kept one into one (for example the "
                         "repo's shared lib) and call it from there")
        if c["why"]:
            lines.append(f"- matched on: {'; '.join(c['why'])}")
        lines.append("")
    return "\n".join(lines)


def save(repo: str, cl: list[dict[str, Any]], meta: dict[str, str]) -> None:
    data = json.loads(BACKLOG.read_text()) if BACKLOG.exists() else {}
    data[repo] = {**meta, "clusters": cl}
    ri.CACHE.mkdir(parents=True, exist_ok=True)
    BACKLOG.write_text(json.dumps(data))


def reminders(repo: str, rel: str) -> list[dict[str, Any]]:
    """Clusters with a member in repo:rel: any repo with a report, except those under "info_only"."""
    if repo in (ri.load_config().get("info_only") or []):
        return []
    try:
        data = json.loads(BACKLOG.read_text())
    except (OSError, ValueError):
        return []
    return [c for c in (data.get(repo) or {}).get("clusters", []) if c.get("kind") != "migration"
            and any(m["repo"] == repo and m["path"] == rel for m in c["members"])]   # a migration stays as it is
