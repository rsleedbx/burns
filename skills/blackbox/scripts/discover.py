"""Discover a snapshot's boxes from its evidence, and describe any box by its seven faces.

Units are the jobs a bundle defines and the apps (bundles with no jobs: services). Each unit's code is
its task files plus the files they call (the call graph, two hops). Boxes come from what the code
touches, not from names:

1. A unit is seeded with the external API families its code calls (gmail, drive, calendar, slack,
   salesforce, ...; generic http, google and databricks calls don't seed).
2. A table takes the labels of the units that write it.
3. An unlabeled unit takes the label of the box whose tables it writes too (counts double) or whose
   inputs it writes (it feeds the box), for a few rounds: the Gmail landing writes what the Gmail fetch
   reads, so it joins the Gmail box. A unit that only reads a box's outputs is that box's consumer: a link,
   not a member. Tables most units touch don't carry labels.
4. A unit whose evidence is split, no label holding 60%, is a hub: its own box (the bundle build, say).
5. Units still unplaced that share tables form a box, named after their tables' common words.
6. A unit with no evidence at all is grouped by its name's leading words.

Overrides in repos.json, per repo, all optional: {"boxes": {"pin": {"<job>": "<box>"}, "rename":
{"<box>": "<name>"}, "merge": {"<name>": ["<box>", ...]}}}. Every box says which of its members were
discovered and which were placed by an override.

Blackbox's own.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from code_graph import Graph
from who_reads import _lists


def _naming() -> dict:
    """repos.json "blackbox": {"container_dirs": top folders whose next folder names the part (a monorepo's
    apps/<name>), "name_noise": words left out of a job group's name (the product's own name)}. Empty by default."""
    cfg = next((d["blackbox"] for d in _lists() if isinstance(d.get("blackbox"), dict)), {})
    return {"container_dirs": tuple(cfg.get("container_dirs") or ()), "name_noise": set(cfg.get("name_noise") or ())}


NAMING = _naming()

GENERIC = {"http", "google", "databricks", "route", ""}
HUB_SHARE = 0.6
ROUNDS = 6
REACH_DEPTH = 5
HUB_TABLE_SHARE = 0.15  # a table more than this share of units touch doesn't carry a label


@dataclass
class Unit:
    id: str  # job key, or app:<bundle dir>
    kind: str  # job, app
    bundle: str
    files: set[str] = field(default_factory=set)
    own: set[str] = field(default_factory=set)  # the files its tasks run (an app: its folder)
    families: Counter = field(default_factory=Counter)
    reads: set[str] = field(default_factory=set)
    writes: set[str] = field(default_factory=set)
    runs_jobs: set[str] = field(default_factory=set)
    limits: list[tuple[str, str]] = field(default_factory=list)  # (name, value) from evidence
    box: str = ""
    how: str = ""  # rest, tables, hub, name, override


@dataclass
class Box:
    name: str
    units: list[Unit]
    how: Counter
    path: str = ""  # parent/child/..., what `show` takes


def rows(db: sqlite3.Connection, q: str, *args) -> list[dict]:
    try:
        cur = db.execute(q, args)
    except sqlite3.OperationalError:  # a face with no rows (a repo without bundles has no jobs table)
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def load_units(snap: Path, evidence: list[dict] | None = None, worktree: Path | None = None
               ) -> tuple[list[Unit], sqlite3.Connection]:
    db = sqlite3.connect(snap / "map.db")
    graph = Graph(snap / "codegraph.db")
    units: dict[str, Unit] = {}
    for t in rows(db, "SELECT job, bundle, file, run_job FROM tasks"):
        u = units.setdefault(t["job"], Unit(t["job"], "job", t["bundle"]))
        if t["file"]:
            u.files.add(t["file"])
        if t["run_job"]:
            u.runs_jobs.add(t["run_job"])
    for j in rows(db, "SELECT job, bundle FROM jobs"):
        units.setdefault(j["job"], Unit(j["job"], "job", j["bundle"]))
    bundles = {r["bundle"] for r in rows(db, "SELECT DISTINCT bundle FROM jobs")}
    all_files = [r["file_path"] for r in rows(db, "SELECT file_path FROM file_versions")]
    job_bundles = {u.bundle for u in units.values()}
    for b in sorted(bundles | _bundles_without_jobs(db)):
        if b in job_bundles:
            continue
        root = str(Path(b).parent)
        u = Unit(f"app:{root}", "app", b)
        u.files = {f for f in all_files if f.startswith(root + "/")}
        units[u.id] = u
    units = {k: u for k, u in units.items() if u.kind != "app" or u.files}
    extra = add_evidence_units(units, evidence or [], db, worktree, set(all_files))
    covered = set().union(*(u.files for u in units.values())) if units else set()
    rest_files = {r[0] for r in db.execute("SELECT DISTINCT file FROM rest")}
    loose = [f for f in all_files if f not in covered and f.endswith(CODE_EXT)]
    if loose and (not units or any(f in rest_files for f in loose)):  # code no job or app runs: its packages
        for prefix, members in package_units(loose).items():
            u = Unit(f"pkg:{prefix}", "package", "")
            u.files = set(members)
            units[u.id] = u
    rest_by_node: dict[str, Counter] = defaultdict(Counter)
    rest_by_file: dict[str, Counter] = defaultdict(Counter)
    for r in rows(db, "SELECT family, file, node_id FROM rest WHERE kind = 'call'"):
        if r["family"] in GENERIC:
            continue
        rest_by_file[r["file"]][r["family"]] += 1
        if r["node_id"]:
            rest_by_node[r["node_id"]][r["family"]] += 1
    uses = defaultdict(lambda: (set(), set()))
    for r in rows(db, "SELECT op, key, file FROM table_uses"):
        if "." not in r["key"] and r["key"].startswith("_"):
            continue  # a temporary view (`_gmail_envelopes`), not a table
        if r["op"] == "read":
            uses[r["file"]][0].add(r["key"])
        elif r["op"] in ("write", "create", "delete"):
            uses[r["file"]][1].add(r["key"])
    for u in units.values():
        own = set(u.files)
        u.own = own
        starts = [n for f in own for n in graph.file_ids(f)]
        reached = graph.reach(starts, depth=REACH_DEPTH, via_instances=True)
        for nid, d in reached.items():  # the APIs its code reaches, nearer counting more
            for fam, n in rest_by_node.get(nid, {}).items():
                u.families[fam] += n / (1 + d)
        for f in own:  # module-level calls in its own files
            for fam, n in rest_by_file[f].items():
                u.families[fam] += 0 if any(rest_by_node.get(x) for x in graph.file_ids(f)) else n
        reached_files = {graph.by_id[n].path for n in reached if n in graph.by_id}
        u.files = own | reached_files
        for f in own | reached_files:  # tables: its own files, and the code it reaches
            u.reads |= uses[f][0]
            u.writes |= uses[f][1]
        u.reads -= u.writes
    for uid, (reads, writes, fams) in extra.items():  # what the evidence says beyond the code
        u = units[uid]
        u.writes |= writes
        u.reads = (u.reads | reads) - u.writes
        u.families.update(fams)
    return list(units.values()), db


def add_evidence_units(units: dict[str, Unit], evidence: list[dict], db: sqlite3.Connection,
                       worktree: Path | None, files: set[str]) -> dict[str, tuple[set[str], set[str], Counter]]:
    """Units from an evidence file (`kind`: unit, executor, read, write, call), such as an export of a
    platform's tools and scheduled jobs that live outside the repo. A unit's executor ties it to the code that implements
    it: the files that name the executor in quotes and make REST calls. Returns each unit's evidence tables and
    API families, added after the code closure."""
    from table_io import table_key

    rest_files = {r[0] for r in db.execute("SELECT DISTINCT file FROM rest WHERE kind = 'call'")}
    impl: dict[str, set[str]] = {}

    def implementing(executor: str) -> set[str]:
        if executor not in impl:
            found: set[str] = set()
            if worktree is not None:
                proc = subprocess.run(["git", "-C", str(worktree), "grep", "-l", "-F", "-e", f'"{executor}"', "-e",
                                       f"'{executor}'", "--", "*.py"], capture_output=True, text=True)
                found = {f for f in proc.stdout.split() if f in rest_files}
            impl[executor] = found
        return impl[executor]

    extra: dict[str, tuple[set[str], set[str], Counter]] = {}
    for r in evidence:
        uid = r.get("unit")
        if not uid:
            continue
        if uid not in units:
            units[uid] = Unit(uid, r.get("group", "evidence") if r["kind"] == "unit" else "evidence", "evidence")
        u = units[uid]
        reads, writes, fams = extra.setdefault(uid, (set(), set(), Counter()))
        if r["kind"] == "unit":
            u.kind = r.get("group") or u.kind
            if r.get("file") in files:
                u.files.add(r["file"])
        elif r["kind"] == "executor":
            u.files |= implementing(r["executor"])
        elif r["kind"] in ("read", "write"):
            key = table_key(r.get("table", ""))
            if key:
                (reads if r["kind"] == "read" else writes).add(key)
        elif r["kind"] == "call" and r.get("family") not in GENERIC:
            fams[r["family"]] += 1
        elif r["kind"] == "limit" and r.get("name"):
            u.limits.append((r["name"], str(r.get("value", ""))))
    return extra


CODE_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".sql", ".scala", ".java", ".go")


def package_units(files: list[str], share: float = 0.25, max_depth: int = 5) -> dict[str, list[str]]:
    """Code files grouped by a folder prefix, as deep as it takes for no group to hold more than `share`
    of them (a large group is split one level further, the rest keep their depth)."""
    code = [f for f in files if f.endswith(CODE_EXT)]
    groups: dict[str, list[str]] = {"": code}
    for depth in range(1, max_depth + 1):
        big = {k: v for k, v in groups.items() if len(v) > share * len(code) and len(v) > 1}
        if not big:
            break
        for k, v in big.items():
            del groups[k]
            for f in v:
                parts = Path(f).parts
                groups.setdefault("/".join(parts[:depth]) if len(parts) > depth else "/".join(parts[:-1]) or ".", []).append(f)
    return {k or ".": v for k, v in groups.items() if v}


def _bundles_without_jobs(db: sqlite3.Connection) -> set[str]:
    files = [r[0] for r in db.execute("SELECT file_path FROM file_versions")]
    return {f for f in files if f.endswith("databricks.yml")}


def unit_links(units: list[Unit], code_weight: float = 0.5, rest_weight: float = 3.0) -> dict[str, dict[str, float]]:
    """Weighted links between units, from what they share. Each shared table, file or API weighs
    1/log2(1 + how many units share it), so what nearly everything touches counts for little:
    both write a table 2x, one writes what the other reads 1x, both reach the same code file 0.5x,
    both call the same API family 1x (scaled by how much of each one's calls it is)."""
    import math

    def idf(n: int) -> float:
        return 1.0 / math.log2(1 + n)

    w: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

    def add(a: str, b: str, x: float) -> None:
        if a != b:
            w[a][b] += x
            w[b][a] += x

    writers, readers, reach = defaultdict(set), defaultdict(set), defaultdict(set)
    for u in units:
        for t in u.writes:
            writers[t].add(u.id)
        for t in u.reads:
            readers[t].add(u.id)
        for f in u.files:
            reach[f].add(u.id)
    n = len(units)
    for t in set(writers) | set(readers):
        ws, rs = sorted(writers[t]), sorted(readers[t])
        k = len(set(ws) | set(rs))
        cap = max(4, HUB_TABLE_SHARE * n)
        if 2 <= len(ws) <= cap:  # co-writers stay linked however many units read the table
            for i, a in enumerate(ws):
                for b in ws[i + 1:]:
                    add(a, b, 2 * idf(len(ws)))
        if k < 2 or k > cap:
            continue
        for a in ws:
            for b in rs:
                add(a, b, idf(k))
    kind = {u.id: u.kind for u in units}
    for f, ids in reach.items():
        if 2 <= len(ids) <= max(4, HUB_TABLE_SHARE * n):
            ids_s = sorted(ids)
            for i, a in enumerate(ids_s):
                for b in ids_s[i + 1:]:
                    if kind[a] == kind[b]:  # shared libraries don't merge a service with the jobs that import them
                        add(a, b, code_weight * idf(len(ids)))
    fam_units: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        for fam in u.families:
            fam_units[fam].append(u)
    for fam, us in fam_units.items():
        for i, a in enumerate(us):
            sa = a.families[fam] / sum(a.families.values())
            for b in us[i + 1:]:
                sb = b.families[fam] / sum(b.families.values())
                add(a.id, b.id, rest_weight * min(sa, sb) * idf(len(us)))
    return w


def propagate(units: list[Unit], links: dict[str, dict[str, float]], rounds: int = 20) -> dict[str, str]:
    """Weighted label propagation: each unit takes the label its links weigh most, until nothing moves.
    Ties keep the current label, then the smaller one, so a run is repeatable."""
    label = {u.id: u.id for u in units}
    order = sorted(label)
    for _ in range(rounds):
        moved = False
        for uid in order:
            votes: Counter = Counter()
            for other, x in links.get(uid, {}).items():
                votes[label[other]] += x
            if not votes:
                continue
            best = max(votes.values())
            cands = sorted(lab for lab, v in votes.items() if v >= best - 1e-9)
            new = label[uid] if label[uid] in cands and votes[label[uid]] >= best - 1e-9 else cands[0]
            if new != label[uid]:
                label[uid] = new
                moved = True
        if not moved:
            break
    return label


# API families by provider: a box whose calls are mostly one provider's, spread over its APIs, takes its name.
PROVIDERS = {"gmail": "google-workspace", "drive": "google-workspace", "calendar": "google-workspace",
             "directory": "google-workspace", "reports": "google-workspace", "slack": "slack",
             "salesforce": "salesforce"}
GENERIC_DIRS = {"pipelines", "notebooks", "publish", "enrich", "ingest", "bronze", "silver", "gold", "reference",
                "scripts", "src", "resources", "jobs", "lib", "libs", "app", "backend", "manual", "checks", "sql"}
TABLE_NOISE = {"raw", "the", "tmp", "bronze", "silver", "gold", "_pipeline", "pipeline", "reference", "account"}


def name_cluster(members: list[Unit], dominance: float = 0.8) -> tuple[str, str]:
    """(name, from what): the API family that clearly dominates the members' calls; else the folder most
    of their own files share; else their tables' common words; else their names."""
    fams: Counter = Counter()
    for u in members:
        fams.update(u.families)
    if fams:
        fam, n = fams.most_common(1)[0]
        callers = [u for u in members if u.families]
        mainly = sum(1 for u in callers if u.families.most_common(1)[0][0] == fam)
        if n / sum(fams.values()) >= dominance and mainly / len(callers) >= dominance:
            return fam, "rest"
        prov: Counter = Counter()
        for f, x in fams.items():
            prov[PROVIDERS.get(f, f)] += x
        pv, pn = prov.most_common(1)[0]
        if pv not in fams and pn / sum(prov.values()) >= dominance:
            return pv, "rest"
    dirs: Counter = Counter()
    for u in members:
        seen = set()
        for f in u.own:
            parts = [x for x in Path(f).parts[:-1] if x not in GENERIC_DIRS and not x.startswith(("0", "1"))]
            if parts:
                seen.add(parts[-1] if len(parts) > 1 and parts[0] in NAMING["container_dirs"] else parts[0])
        dirs.update(seen)
    words: Counter = Counter()
    for u in members:
        for t in u.writes or u.reads:
            words.update({w for w in re.split(r"[._]", t) if len(w) > 2 and w not in TABLE_NOISE
                          and re.fullmatch(r"[a-z][a-z0-9]*", w)})
    if dirs and len(members) > 1:
        d, n = dirs.most_common(1)[0]
        if n / len(members) >= 0.6:
            return (f"{d}:{words.most_common(1)[0][0]}" if words else d), "code"
    if words:
        return "_".join(w for w, _ in words.most_common(2)), "tables"
    return _name_group(members[0].id), "name"


def cluster(units: list[Unit], code_weight: float, rest_weight: float, dominance: float) -> list[Box]:
    """One level of boxes over these units (no overrides)."""
    label = propagate(units, unit_links(units, code_weight, rest_weight))
    groups: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        groups[label[u.id]].append(u)
    used: Counter = Counter()
    out = []
    for members in sorted(groups.values(), key=lambda m: (-len(m), m[0].id)):
        name, how = name_cluster(members, dominance)
        used[name] += 1
        if used[name] > 1:
            name = f"{name}_{used[name]}"
        out.append(Box(name, members, Counter({how: len(members)})))
    return out


def children(box: Box) -> list[Box]:
    """The box zoomed in: its members re-clustered on the APIs they call and the tables they write,
    with shared code counting little, so a crawler splits by source."""
    if len(box.units) < 2:
        return []
    kids = cluster(box.units, code_weight=0.05, rest_weight=8.0, dominance=0.6)
    for k in kids:
        k.path = f"{box.path}/{k.name}"
    return kids if len(kids) > 1 else []


def discover(units: list[Unit], overrides: dict | None = None) -> list[Box]:
    overrides = overrides or {}
    hubs = {u.id for u in units if len(u.runs_jobs) >= 3}  # orchestrators: their own boxes
    for u in units:
        if u.id in hubs:
            u.box, u.how = f"hub:{_short(u.id)}", "hub"
    rest = [u for u in units if u.id not in hubs]
    for bx in cluster(rest, code_weight=0.5, rest_weight=3.0, dominance=0.8):
        for u in bx.units:
            u.box, u.how = (bx.name if len(bx.units) > 1 or next(iter(bx.how)) != "name" else f"group:{bx.name}"), next(iter(bx.how))
    pins = overrides.get("pin") or {}
    for u in units:
        if u.id in pins:
            u.box, u.how = pins[u.id], "override"
    merges = {old: new for new, olds in (overrides.get("merge") or {}).items() for old in olds}
    rename = overrides.get("rename") or {}
    boxes: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        b = merges.get(u.box, u.box)
        if b != u.box:
            u.how = "override"
        u.box = rename.get(b, b)
        boxes[u.box].append(u)
    return sorted((Box(name, us, Counter(u.how for u in us), name) for name, us in boxes.items()),
                  key=lambda b: (-len(b.units), b.name))


def _short(job: str) -> str:
    return job.removeprefix("app:")


def _name_group(job: str) -> str:
    words = [w for w in re.split(r"[_\-/:.]+", job.removeprefix("app:")) if w]
    generic = {"job", "prod", "dev", "the"} | NAMING["name_noise"]
    keep = [w for w in words if w not in generic] or words
    return "_".join(keep[:2]) if keep else job


# -- faces --------------------------------------------------------------------------------------


def box_links(boxes: list[Box]) -> list[tuple[str, str, str, list[str]]]:
    """(from box, to box, kind, what) for the tables one box writes and another reads, and the jobs one runs."""
    writer: dict[str, set[str]] = defaultdict(set)
    where = {u.id: b.name for b in boxes for u in b.units}
    for b in boxes:
        for u in b.units:
            for t in u.writes:
                writer[t].add(b.name)
    links: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for b in boxes:
        for u in b.units:
            for t in u.reads:
                for w in writer.get(t, ()):
                    if w != b.name:
                        links[(w, b.name, "table")].add(t)
            for j in u.runs_jobs:
                if where.get(j) and where[j] != b.name:
                    links[(b.name, where[j], "runs")].add(j)
    return [(a, z, k, sorted(v)) for (a, z, k), v in sorted(links.items())]


def faces(db: sqlite3.Connection, units: list[Unit], all_units: list[Unit]) -> dict[str, list[dict]]:
    """The seven faces of a set of units (a box, or one job)."""
    ids = {u.id for u in units}
    files = set().union(*(u.files for u in units)) if units else set()
    writes = set().union(*(u.writes for u in units)) if units else set()
    reads = set().union(*(u.reads for u in units)) - writes if units else set()
    writers = defaultdict(set)
    readers = defaultdict(set)
    for u in all_units:
        for t in u.writes:
            writers[t].add(u.box)
        for t in u.reads:
            readers[t].add(u.box)
    mine = {u.box for u in units}
    out: dict[str, list[dict]] = {}
    out["inputs"] = [{"table": t, "written by": ", ".join(sorted(writers[t] - mine)) or "(no unit in this repo)"}
                     for t in sorted(reads)]
    out["outputs"] = [{"table": t, "read by": ", ".join(sorted(readers[t] - mine)) or "(nothing else here)"}
                      for t in sorted(writes)]
    ph = ",".join("?" * len(files)) or "''"
    out["external calls"] = rows(db, f"SELECT family, method, target, count(*) AS sites, min(file) AS example FROM rest"
                                     f" WHERE kind = 'call' AND file IN ({ph}) GROUP BY family, method, target"
                                     f" ORDER BY family, method", *sorted(files))
    out["serves"] = rows(db, f"SELECT method, target, file FROM rest WHERE kind = 'serves' AND file IN ({ph})"
                             f" ORDER BY target", *sorted(files))
    owners = sorted(ids | {f"{i}.%" for i in ids})
    cond = " OR ".join(["owner = ?"] * len(ids) + ["owner LIKE ?"] * len(ids) + [f"file IN ({ph})"])
    out["controls"] = rows(db, f"SELECT kind, name, \"default\", CASE WHEN documented THEN 'yes' ELSE 'no' END AS documented,"
                               f" owner FROM controls WHERE {cond} GROUP BY kind, name ORDER BY documented, kind, name",
                           *sorted(ids), *[f"{i}.%" for i in sorted(ids)], *sorted(files)) if ids else []
    out["limits"] = rows(db, f"SELECT name, value, source, owner FROM limits WHERE {cond} GROUP BY name, value"
                             f" ORDER BY name", *sorted(ids), *[f"{i}.%" for i in sorted(ids)], *sorted(files)) if ids else []
    out["limits"] += [{"name": n, "value": v, "source": "evidence", "owner": u.id} for u in units for n, v in u.limits]
    jph = ",".join("?" * len(ids)) or "''"
    out["schedules"] = rows(db, f"SELECT j.job, j.trigger, j.schedule, j.trigger_detail, j.paused AS paused_base,"
                                f" group_concat(t.target || ': ' || CASE WHEN t.paused THEN 'paused' ELSE"
                                f" coalesce(nullif(t.schedule, ''), t.trigger) END, '; ') AS per_target"
                                f" FROM jobs j LEFT JOIN job_targets t ON t.job = j.job AND t.bundle = j.bundle"
                                f" WHERE j.job IN ({jph}) GROUP BY j.job ORDER BY j.job", *sorted(ids))
    out["graph"] = [{"unit": u.id, "kind": u.kind, "how placed": u.how, "files": len(u.files),
                     "calls": ", ".join(f"{k} {v}" for k, v in u.families.most_common(4)),
                     "runs": ", ".join(sorted(u.runs_jobs))} for u in units]
    return out


# -- several systems ------------------------------------------------------------------------------

GENERIC_SEGMENTS = {"api", "v1", "v2", "v3", "health", "__health__", "status", "internal", "public", "rest", "",
                    "info", "me", "list", "get", "search", "stats", "config", "settings", "version", "ping", "login",
                    "logout", "user", "users", "id", "data", "items", "query", "run", "runs", "events"}
ENV_SUFFIX = re.compile(r"_(dev|development|staging|stg|prod|production|test|dogfood|preview)(?=\.|$)")


def logical_table(key: str) -> str:
    """A table key without environment suffixes: uco_dev.uco_suggested_updates -> uco.uco_suggested_updates."""
    return ENV_SUFFIX.sub("", key)


PLATFORM_PATH = re.compile(r"/api/[0-9]\.[0-9]/|/scim/|/oidc/|/2\.[01]/")  # Databricks platform APIs, not an app's routes


def path_segments(target: str) -> list[str]:
    """A URL or route as comparable segments: host and scheme gone, `{x}`, `:x`, `<x>` and holes as `*`."""
    t = re.sub(r"^[a-z]+://[^/]+", "", target.strip().strip("'\"`"))
    t = re.sub(r"^\{[^}]*\}", "", t)  # a hole for the base URL: {config['Bundle_api_url']}/...
    t = t.split("?", 1)[0]
    segs = [x for x in t.split("/") if x]
    return ["*" if re.fullmatch(r"\{.*\}|:\w+|<[^>]+>|\$\{.*\}|\*", x) else x.lower() for x in segs]


def route_match(client: list[str], server: list[str]) -> int:
    """How many literal segments a call and a route share, aligned from the end (prefixes and base URLs
    differ between a client and a server). 0 when any compared pair differs, or none is distinctive."""
    n = min(len(client), len(server))
    if n == 0:
        return 0
    score, distinctive = 0, False
    for c, s in zip(reversed(client[-n:]), reversed(server[-n:]), strict=True):
        if c == "*" or s == "*":
            continue
        if c != s:
            return 0
        score += 1
        distinctive |= c not in GENERIC_SEGMENTS and (score > 1 or len(c) >= 10 or "-" in c or "_" in c)
    if score == 1 and not distinctive:
        return 0
    return score if distinctive or score > 1 and any(x not in GENERIC_SEGMENTS for x in client if x != "*") else 0


@dataclass
class System:
    name: str
    repos: list[str]
    boxes: list[Box]
    units: list[Unit]
    rest: list[dict]  # every REST row, with its repo and box
    tables_written: dict[str, set[str]]  # table -> boxes
    tables_read: dict[str, set[str]]
    families: Counter
    imports: list = field(default_factory=list)   # each import, with its repo and box (snapshots with the face)
    packages: dict = field(default_factory=dict)  # top-level package -> the boxes that hold it
    scripts: dict = field(default_factory=dict)   # script file -> its box
    script_calls: list = field(default_factory=list)  # each script run, with its repo and box


def load_system(name: str, repos: list[tuple[str, Path, dict]], evidence: dict[str, list[dict]] | None = None,
                worktrees: dict[str, Path] | None = None) -> System:
    """A system from one or more repo snapshots: (repo, snapshot dir, overrides)."""
    boxes, units, rest = [], [], []
    written: dict[str, set[str]] = defaultdict(set)
    read: dict[str, set[str]] = defaultdict(set)
    fams: Counter = Counter()
    imports: list = []
    packages: dict[str, set[str]] = defaultdict(set)
    scripts: dict[str, str] = {}
    calls: list = []
    for repo, snap, overrides in repos:
        us, db = load_units(snap, (evidence or {}).get(repo), (worktrees or {}).get(repo))
        bs = discover(us, overrides)
        prefix = f"{repo}:" if len(repos) > 1 else ""
        file_box = {}
        for b in bs:
            b.path = b.name = prefix + b.name
            for u in b.units:
                for f in u.files:
                    file_box.setdefault(f, b.name)
                for t in u.writes:
                    written[logical_table(t)].add(b.name)
                for t in u.reads:
                    read[logical_table(t)].add(b.name)
                fams.update(u.families)
        for r in rows(db, "SELECT kind, family, method, target, file, line, function FROM rest WHERE kind IN ('call', 'serves')"):
            rest.append({**r, "repo": repo, "box": file_box.get(r["file"], f"{prefix}(code no job runs)")})
        for r in _face_rows(db, "imports", "SELECT * FROM imports"):
            imports.append({**r, "repo": repo, "box": file_box.get(r["file"], f"{prefix}(code no job runs)")})
        for r in _face_rows(db, "packages", "SELECT package, file FROM packages"):
            pkg_dir = r["file"].rsplit("/", 1)[0] + "/"
            owner = file_box.get(r["file"]) or next((b for f, b in file_box.items() if f.startswith(pkg_dir)),
                                                    f"{prefix}(code no job runs)")
            packages[r["package"]].add(owner)
        for r in _face_rows(db, "scripts", "SELECT file FROM scripts"):
            d = r["file"].rsplit("/", 1)[0] + "/" if "/" in r["file"] else ""
            scripts[r["file"]] = file_box.get(r["file"]) or next(
                (b for f, b in file_box.items() if d and f.startswith(d)), f"{prefix}(code no job runs)")
        for r in _face_rows(db, "script_calls", "SELECT * FROM script_calls"):
            calls.append({**r, "repo": repo, "box": scripts.get(r["file"]) or file_box.get(r["file"], f"{prefix}(code no job runs)")})
        boxes += bs
        units += us
    return System(name, [r for r, _s, _o in repos], boxes, units, rest, written, read, fams, imports, dict(packages),
                  scripts, calls)


def script_matches(tail: str, files) -> list[str]:
    """The files a called path's literal tail can name: those ending in it, by whole segments."""
    return [f for f in files if f == tail or f.endswith("/" + tail)]


def _face_rows(db, table: str, sql: str) -> list[dict]:
    """A face's rows, or none when the snapshot predates it or the face was empty."""
    cols = [c[1] for c in db.execute(f"PRAGMA table_info({table})")]
    return rows(db, sql) if cols and cols != ["empty"] else []


def system_links(systems: list[System]) -> list[dict]:
    """Links between systems, each with its evidence: REST calls to routes another system serves (best
    match only), tables one writes and another reads, and API families both call (an overlap)."""
    links = []
    for a in systems:
        for b in systems:
            if a is b:
                continue
            routes = [(r, path_segments(r["target"])) for r in b.rest if r["kind"] == "serves"]
            for c in a.rest:
                if c["kind"] != "call" or c["family"] not in ("http", "databricks") or PLATFORM_PATH.search(c["target"]):
                    continue
                cs = path_segments(c["target"])
                best = max(((route_match(cs, ss), r) for r, ss in routes), key=lambda x: x[0], default=(0, None))
                if best[0] == 0:
                    continue
                score = best[0]
                hits = [r for r, ss in routes if route_match(cs, ss) == score]
                exact = [r for r in hits if r["method"] == c["method"]]
                for r in exact or hits:
                    if exact or not c["method"] or c["method"] == "?" or r["method"] in ("API_ROUTE", "ROUTE"):
                        links.append({"from": a.name, "from box": c["box"], "to": b.name, "to box": r["box"], "kind": "REST",
                                      "evidence": f"{c['method']} {c['target'][:70]} ({c['function'] or c['file']}) -> {r['method']} {r['target']} ({r['file']})"})
            # an import of a top-level package the other system defines and this one doesn't (put on sys.path by
            # a checkout or installed: the module name is what links them)
            for i in a.imports:
                if i["top"] in b.packages and i["top"] not in a.packages:
                    for tbox in sorted(b.packages[i["top"]]):
                        links.append({"from": a.name, "from box": i["box"], "to": b.name, "to box": tbox, "kind": "import",
                                      "evidence": f"{i['module']}{' import ' + i['names'] if i.get('names') else ''}"
                                                  f" ({i['file']}:{i['line']})"})
            # a script run, deployed, read or named by path (the link's kind is that action): its literal tail (folder and file at least, or a file name only the other system
            # has, once) matches a script there and none here
            for c in a.script_calls:
                there, here = script_matches(c["tail"], b.scripts), script_matches(c["tail"], a.scripts)
                if not there or here or ("/" not in c["tail"] and len(there) > 1):
                    continue
                for f in there:
                    via = f" = {c['resolved']}" if c.get("resolved") and c["resolved"] != c["path"] else ""
                    links.append({"from": a.name, "from box": c["box"], "to": b.name, "to box": b.scripts[f],
                                  "kind": c.get("action") or "runs",
                                  "evidence": f"{c['path']}{via} ({c['file']}:{c['line']}) -> {f}"})
            for t, wboxes in a.tables_written.items():
                if "{" in t:  # a placeholder can't name the same table in two systems
                    continue
                for rbox in sorted(b.tables_read.get(t, ())):
                    for wbox in sorted(wboxes):
                        links.append({"from": a.name, "from box": wbox, "to": b.name, "to box": rbox, "kind": "table",
                                      "evidence": t})
        for b in systems:
            if a.name < b.name:
                for fam in sorted(set(a.families) & set(b.families)):
                    links.append({"from": a.name, "from box": "", "to": b.name, "to box": "", "kind": "both call",
                                  "evidence": fam})
    seen, out = set(), []
    for x in links:
        k = (x["from box"], x["to box"], x["kind"], x["evidence"])
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out
