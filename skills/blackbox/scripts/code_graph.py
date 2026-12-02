# Vendored copy of shared unit 'codegraph': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""A CodeGraph index (tree-sitter + SQLite), read-only: functions and methods, who calls whom, and what's near.

    from code_graph import Graph
    g = Graph(Path(".../.codegraph/codegraph.db"))
    m = g.enclosing("crawler/x/gmail_fetch.py", 807)       # the narrowest function or method around a line
    g.callers(m.id, n=3)                                     # ["build (jobs/j.py:403)", ...]
    g.caller_chains(m.id, depth=6)                           # [[m, caller, its caller, ...], ...] up to entry points
    g.file_neighbors(["a.py"], hops=1)                       # files the given ones call or are called from

The index is opened immutable (no lock, no write), so it can be read while CodeGraph syncs another copy.
`calls` edges go from caller (source) to callee (target). CodeGraph resolves calls by name, so a call
through an instance (`fetcher.fetch()`), an interface or a generic can be missing. For a method with no
resolved callers, `caller_chains` falls back to the unresolved calls of its name in the files that use
its class, and to the functions that create the class; those links are `inferred`.

Standard library only. Shared by the blackbox skill and other code tools.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CALLABLE = ("method", "function")
CALL_EDGES = ("calls", "instantiates")


@dataclass(frozen=True)
class Method:
    id: str
    name: str
    qname: str
    path: str
    start: int
    end: int
    kind: str = "function"


@dataclass(frozen=True)
class Link:
    """One step of a caller chain: the method, and whether CodeGraph resolved the call into the one before."""

    method: Method
    inferred: bool = False


def connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?immutable=1", uri=True)


class Graph:
    """The functions and methods of an index, its call edges, and lookups on them."""

    def __init__(self, db: Path, edge_kinds: tuple[str, ...] = ("calls",)):
        self.db = db
        self.con = connect(db)
        self.edge_kinds = edge_kinds
        self._methods: tuple[dict[str, Method], dict[str, list[Method]]] | None = None
        self._edges: tuple[dict[str, list[tuple[str, int]]], dict[str, list[str]]] | None = None

    # The methods and the call edges load on first use, so a file-level query doesn't read them.
    @property
    def by_id(self) -> dict[str, Method]:
        return self._load_methods()[0]

    @property
    def by_file(self) -> dict[str, list[Method]]:
        return self._load_methods()[1]

    @property
    def callers_of(self) -> dict[str, list[tuple[str, int]]]:
        return self._load_edges()[0]

    @property
    def callees_of(self) -> dict[str, list[str]]:
        return self._load_edges()[1]

    def _load_methods(self) -> tuple[dict[str, Method], dict[str, list[Method]]]:
        if self._methods is None:
            by_id: dict[str, Method] = {}
            by_file: dict[str, list[Method]] = defaultdict(list)
            q = (f"SELECT id, name, coalesce(qualified_name, name), file_path, start_line, end_line, kind FROM nodes"
                 f" WHERE kind IN ({','.join('?' * len(CALLABLE))})")
            for row in self.con.execute(q, CALLABLE):
                m = Method(*row)
                by_id[m.id] = m
                by_file[m.path].append(m)
            self._methods = (by_id, by_file)
        return self._methods

    def _load_edges(self) -> tuple[dict[str, list[tuple[str, int]]], dict[str, list[str]]]:
        if self._edges is None:
            callers_of: dict[str, list[tuple[str, int]]] = defaultdict(list)
            callees_of: dict[str, list[str]] = defaultdict(list)
            q = f"SELECT source, target, line FROM edges WHERE kind IN ({','.join('?' * len(self.edge_kinds))})"
            for src, tgt, line in self.con.execute(q, self.edge_kinds):
                callers_of[tgt].append((src, line or 0))
                callees_of[src].append(tgt)
            self._edges = (callers_of, callees_of)
        return self._edges

    # -- lookups ---------------------------------------------------------------------------------------

    def enclosing(self, path: str, line: int) -> Method | None:
        """The smallest function or method of the file whose lines include `line`."""
        found = [m for m in self.by_file.get(path, []) if m.start <= line <= m.end]
        return min(found, key=lambda m: m.end - m.start) if found else None

    def enclosing_all(self, path: str, line: int) -> list[Method]:
        """Every function or method around a line, narrowest first (a closure, then the function it's in)."""
        return sorted((m for m in self.by_file.get(path, []) if m.start <= line <= m.end), key=lambda m: m.end - m.start)

    def node_of(self, path: str, start: int, name: str) -> Method | None:
        """The method at a file and start line; else the same-named one nearest to that line."""
        exact = [m for m in self.by_file.get(path, []) if m.start == start]
        if exact:
            return exact[0]
        cands = [m for m in self.by_file.get(path, []) if m.name == name]
        return min(cands, key=lambda m: abs(m.start - start)) if cands else None

    def signature(self, method_id: str) -> str:
        row = self.con.execute("SELECT signature FROM nodes WHERE id = ?", (method_id,)).fetchone()
        return (row[0] or "") if row else ""

    def named(self, name: str) -> list[Method]:
        return [m for m in self.by_id.values() if m.name == name]

    def file_node(self, path: str) -> str | None:
        row = self.con.execute("SELECT id FROM nodes WHERE file_path = ? AND kind = 'file' LIMIT 1", (path,)).fetchone()
        return row[0] if row else None

    # -- degrees and callers -------------------------------------------------------------------------------

    def in_degree(self, method_id: str) -> int:
        return len(self.callers_of.get(method_id, []))

    def fan_in(self) -> Counter:
        """Distinct callers per method (calls between methods only)."""
        return Counter(t for t, srcs in self.callers_of.items() if t in self.by_id
                       for _ in {s for s, _l in srcs if s in self.by_id})

    def fan_out(self) -> Counter:
        return Counter(s for s, tgts in self.callees_of.items() if s in self.by_id
                       for _ in {t for t in tgts if t in self.by_id})

    def callers(self, method_id: str, n: int = 3) -> list[str]:
        """Up to n callers as "name (path:line)", the first by path and line, without repeats."""
        seen: list[tuple[str, str, int]] = []
        for src, line in self.callers_of.get(method_id, []):
            m = self.by_id.get(src)
            if m is None:
                continue
            key = (m.name, m.path, line)
            if key not in seen:
                seen.append(key)
        seen.sort(key=lambda k: (k[1], k[2]))
        return [f"{name} ({path}:{line})" for name, path, line in seen[:n]]

    def inferred_callers(self, method_id: str) -> list[str]:
        """For a method with no resolved callers: the unresolved calls of its name in files that create,
        import or reference its class, and the functions that create the class."""
        m = self.by_id.get(method_id)
        if m is None or m.kind != "method":
            return []
        cls = self.con.execute(
            "SELECT e.source, c.name FROM edges e JOIN nodes c ON c.id = e.source"
            " WHERE e.target = ? AND e.kind = 'contains' AND c.kind = 'class'", (method_id,)).fetchone()
        if not cls:
            return []
        makers = [r[0] for r in self.con.execute(
            "SELECT DISTINCT source FROM edges WHERE target = ? AND kind IN ('instantiates', 'calls')", (cls[0],))]
        files = {r[0] for r in self.con.execute(
            "SELECT DISTINCT n.file_path FROM edges e JOIN nodes n ON n.id = e.source"
            " WHERE e.target = ? AND e.kind IN ('instantiates', 'calls', 'references', 'imports')", (cls[0],))}
        if not self._has_table("unresolved_refs"):
            return makers
        files |= {r[0] for r in self.con.execute(
            "SELECT DISTINCT file_path FROM unresolved_refs WHERE name_tail = ? AND reference_name LIKE ?",
            (cls[1], f"%{cls[1]}%"))}
        named = [r[0] for r in self.con.execute(
            f"SELECT DISTINCT from_node_id FROM unresolved_refs WHERE name_tail = ? AND reference_kind = 'calls'"
            f" AND file_path IN ({','.join('?' * len(files))})", (m.name, *sorted(files)))] if files else []
        return list(dict.fromkeys(named + makers))

    def caller_chains(self, method_id: str, depth: int = 6, fanout: int = 8) -> list[list[Link]]:
        """Chains up from a method: [start, its caller, that one's caller, ...], each ending at an entry point
        (nothing in the index calls it) or at `depth`. A caller found only by inference is marked."""
        def link(nid: str, inferred: bool) -> Link:
            m = self.by_id.get(nid) or self._any_node(nid)
            return Link(m, inferred)

        chains: list[list[Link]] = []

        def walk(nid: str, path: list[Link], ids: list[str]) -> None:
            resolved = [s for s, _l in self.callers_of.get(nid, [])]
            parents = [(p, False) for p in dict.fromkeys(resolved)] or [(p, True) for p in self.inferred_callers(nid)]
            parents = [(p, inf) for p, inf in parents if p not in ids]
            if not parents or len(path) > depth:
                chains.append(path)
                return
            for p, inf in parents[:fanout]:
                walk(p, path + [link(p, inf)], ids + [p])

        walk(method_id, [link(method_id, False)], [method_id])
        return chains

    def reach(self, start_ids: list[str], depth: int = 4, via_instances: bool = False) -> dict[str, int]:
        """Every node the start nodes reach through calls, with its distance (0 for a start). With
        via_instances, a node that creates a class also reaches that class's methods (calls through the
        instance are what CodeGraph leaves unresolved)."""
        dist = {s: 0 for s in start_ids}
        frontier = list(start_ids)
        for d in range(1, depth + 1):
            nxt = []
            for node in frontier:
                targets = list(self.callees_of.get(node, []))
                if via_instances:
                    for (cls,) in self.con.execute(
                            "SELECT target FROM edges WHERE source = ? AND kind = 'instantiates'", (node,)):
                        targets += [m for (m,) in self.con.execute(
                            "SELECT target FROM edges WHERE source = ? AND kind = 'contains'", (cls,))]
                for t in targets:
                    if t not in dist:
                        dist[t] = d
                        nxt.append(t)
            if not nxt:
                break
            frontier = nxt
        return dist

    def file_ids(self, path: str) -> list[str]:
        """Every node of a file (the file node, its functions and methods): start points for reach()."""
        return [r[0] for r in self.con.execute("SELECT id FROM nodes WHERE file_path = ?", (path,))]

    # -- files -------------------------------------------------------------------------------------------

    def file_neighbor_counts(self, files: list[str], hops: int = 1, kinds: tuple[str, ...] = ("calls", "references"),
                             keep: Callable[[str], bool] | None = None, start_weight: int = 100) -> Counter:
        """How connected each file within `hops` edges of the given ones is (callers and callees both ways).
        The given files count `start_weight`, so they rank first. `keep` drops the files it returns False
        for (test files, say) before they count or spread."""
        out: Counter = Counter({f: start_weight for f in files})
        frontier = set(files)
        for _ in range(hops):
            if not frontier:
                break
            ph, kp = ",".join("?" * len(frontier)), ",".join("?" * len(kinds))
            q = (f"SELECT n2.file_path FROM nodes n1 JOIN edges e ON e.source = n1.id JOIN nodes n2 ON n2.id = e.target"
                 f" WHERE n1.file_path IN ({ph}) AND e.kind IN ({kp})"
                 f" UNION ALL SELECT n1.file_path FROM nodes n1 JOIN edges e ON e.source = n1.id"
                 f" JOIN nodes n2 ON n2.id = e.target WHERE n2.file_path IN ({ph}) AND e.kind IN ({kp})")
            found = [r[0] for r in self.con.execute(q, (*frontier, *kinds, *frontier, *kinds))
                     if r[0] and (keep is None or keep(r[0]))]
            for f in found:
                out[f] += 1
            frontier = set(found) - frontier
        return out

    def file_neighbors(self, files: list[str], hops: int = 1, kinds: tuple[str, ...] = ("calls", "references"),
                       limit: int = 30, keep: Callable[[str], bool] | None = None) -> list[str]:
        """The given files plus the files `hops` edges away, most connected first (file_neighbor_counts)."""
        return [f for f, _ in self.file_neighbor_counts(files, hops, kinds, keep).most_common(limit)]

    def file_pairs(self) -> set[tuple[str, str]]:
        """(caller file, callee file) for each call between methods of different files."""
        return {(self.by_id[s].path, self.by_id[t].path) for t, srcs in self.callers_of.items() if t in self.by_id
                for s, _l in srcs if s in self.by_id and self.by_id[s].path != self.by_id[t].path}

    # -- helpers -----------------------------------------------------------------------------------------

    def _any_node(self, nid: str) -> Method:
        row = self.con.execute(
            "SELECT id, name, coalesce(qualified_name, name), file_path, start_line, end_line, kind FROM nodes WHERE id = ?",
            (nid,)).fetchone()
        return Method(*row) if row else Method(nid, nid, nid, "", 0, 0, "")

    def _has_table(self, name: str) -> bool:
        return bool(self.con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone())
