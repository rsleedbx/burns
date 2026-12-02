"""How a repo's blackbox map changes across commits: snapshots over a range, what changed between them, and
the commit where one fact changed.

Facts are read from a snapshot's map.db, each as a selector and a value:

| Selector | Value |
|---|---|
| `rest:<family>:<method> <target>` | the calling functions |
| `job:<job>` | its trigger, schedule and pause state, per target |
| `limit:<name>` | its values (and where) |
| `control:<name>` | its defaults (and whether documented) |
| `table:<op>:<key>` | the files that read or write it |
| `box:<unit>` | the box discovery puts the unit in (only when boxes are asked for) |

`changes` diffs every fact between consecutive snapshots. `when` takes a selector, or a word that names
facts (`max_fetches` matches `limit:max_fetches` and `control:max_fetches`), and bisects the commits between
the two snapshots where its value differs, building snapshots on the way, to the first commit with the new
value.

Blackbox's own.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path


def utc(iso: str):
    """An ISO time with an offset as UTC (commit times carry their author's offset)."""
    import datetime as dt

    return dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc)


def facts(map_db: Path) -> dict[str, str]:
    """Every fact of a snapshot: selector -> a stable text value."""
    db = sqlite3.connect(map_db)
    out: dict[str, set[str]] = defaultdict(set)

    def rows(q: str) -> list[tuple]:
        try:
            return db.execute(q).fetchall()
        except sqlite3.OperationalError:
            return []

    for fam, method, target, fn in rows("SELECT family, method, target, function FROM rest WHERE kind IN ('call', 'serves')"):
        out[f"rest:{fam}:{method} {target}"].add(fn or "")
    for job, trig, sched, paused in rows("SELECT job, trigger, schedule, paused FROM jobs"):
        out[f"job:{job}"].add(f"base {trig} {sched}{' paused' if paused else ''}".strip())
    for job, target, trig, sched, paused in rows("SELECT job, target, trigger, schedule, paused FROM job_targets"):
        out[f"job:{job}"].add(f"{target} {trig} {sched}{' paused' if paused else ''}".strip())
    for name, value, file in rows("SELECT name, value, file FROM limits"):
        out[f"limit:{name}"].add(f"{value} ({file})")
    for kind, name, default, documented in rows('SELECT kind, name, "default", documented FROM controls'):
        out[f"control:{name}"].add(f"{kind}={default}{' documented' if documented else ''}")
    for op, key, file in rows("SELECT op, key, file FROM table_uses WHERE op != 'alter'"):
        out[f"table:{op}:{key}"].add(file)
    return {k: "; ".join(sorted(v)) for k, v in out.items()}


def diff(old: dict[str, str], new: dict[str, str]) -> list[tuple[str, str, str, str]]:
    """(change, selector, old value, new value): added, removed, changed."""
    out = []
    for k in sorted(set(old) | set(new)):
        if k not in old:
            out.append(("added", k, "", new[k]))
        elif k not in new:
            out.append(("removed", k, old[k], ""))
        elif old[k] != new[k]:
            out.append(("changed", k, old[k], new[k]))
    return out


def select(all_facts: dict[str, str], query: str) -> list[str]:
    """The selectors a query names: an exact selector, or every selector whose name part is the word."""
    if query in all_facts or ":" in query and not query.endswith(":"):
        return [query]
    return sorted(k for k in all_facts if k.split(":", 1)[-1].split(" ")[0] == query or k.endswith(f":{query}"))


def commits(repo: Path, ref: str, paths: list[str], since: str = "", until: str = "") -> list[tuple[str, str, str, str]]:
    """(sha, committed ISO time, author, subject) of the first-parent commits on ref that touch the paths, oldest first."""
    pathspec = [p.lstrip("/") if not p.startswith("!") else f":(exclude){p[1:].lstrip('/')}" for p in paths]
    args = ["git", "-C", str(repo), "log", "--first-parent", "--reverse", "--format=%H%x09%cI%x09%an%x09%s"]
    if since:
        args.append(f"--since={since}")
    if until:
        args.append(f"--until={until}")
    proc = subprocess.run([*args, ref, "--", *pathspec], capture_output=True, text=True, check=True)
    return [tuple(ln.split("\t", 3)) for ln in proc.stdout.splitlines() if ln.count("\t") >= 3]  # type: ignore[misc]


def daily(cs: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    """The last commit of each day."""
    last: dict[str, tuple[str, str, str, str]] = {}
    for c in cs:
        last[c[1][:10]] = c
    return [last[d] for d in sorted(last)]


def bisect(items: list, value_at: Callable[[object], str], lo_value: str) -> int:
    """The index of the first item whose value differs from lo_value, where items[0] has lo_value and the last
    item doesn't. Assumes one change between them (the answer is the first change point it meets)."""
    lo, hi = 0, len(items) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if value_at(items[mid]) == lo_value:
            lo = mid
        else:
            hi = mid
    return hi
