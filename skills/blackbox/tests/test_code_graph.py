# Vendored copy of shared unit 'codegraph': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""Offline tests for the shared code_graph and codegraph_build units, on a tiny index and a tiny repo."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codegraph_build as cgb  # noqa: E402
from code_graph import Graph  # noqa: E402


def tiny_index(tmp: Path) -> Path:
    db = tmp / "codegraph.db"
    g = sqlite3.connect(db)
    g.executescript(
        "CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, start_line INT,"
        " end_line INT, signature TEXT);"
        "CREATE TABLE edges (source TEXT, target TEXT, kind TEXT, line INT);"
        "CREATE TABLE unresolved_refs (from_node_id TEXT, reference_name TEXT, reference_kind TEXT, file_path TEXT,"
        " name_tail TEXT);")
    g.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        ("cls", "class", "Fetcher", "Fetcher", "lib/f.py", 1, 50, None),
        ("m", "method", "fetch", "Fetcher::fetch", "lib/f.py", 10, 40, "(self, url: str)"),
        ("inner", "function", "_do", "Fetcher::fetch::_do", "lib/f.py", 20, 30, "()"),
        ("job", "function", "run", "run", "jobs/j.py", 1, 30, "()"),
        ("main", "function", "main", "main", "jobs/j.py", 31, 40, "()"),
        ("fj", "file", "j.py", "j.py", "jobs/j.py", 1, 60, None),
    ])
    g.executemany("INSERT INTO edges VALUES (?, ?, ?, ?)", [
        ("cls", "m", "contains", None), ("job", "cls", "instantiates", 5), ("main", "job", "calls", 35),
        ("m", "inner", "calls", 25)])
    g.execute("INSERT INTO unresolved_refs VALUES ('job', 'f.fetch', 'calls', 'jobs/j.py', 'fetch')")
    g.commit()
    g.close()
    return db


def test_lookups(tmp_path: Path) -> None:
    g = Graph(tiny_index(tmp_path))
    assert g.enclosing("lib/f.py", 25).id == "inner"  # the narrowest
    assert [m.id for m in g.enclosing_all("lib/f.py", 25)] == ["inner", "m"]
    assert g.enclosing("lib/f.py", 45) is None
    assert g.file_node("jobs/j.py") == "fj"
    assert g.node_of("lib/f.py", 10, "fetch").id == "m" and g.node_of("lib/f.py", 11, "fetch").id == "m"
    assert g.signature("m") == "(self, url: str)"
    assert g.callers("job") == ["main (jobs/j.py:35)"]
    assert g.in_degree("inner") == 1 and g.fan_out()["m"] == 1


def test_caller_chains_infer_calls_through_an_instance(tmp_path: Path) -> None:
    g = Graph(tiny_index(tmp_path))
    chains = g.caller_chains("m", depth=5)
    assert [[(link.method.qname, link.inferred) for link in c] for c in chains] == [
        [("Fetcher::fetch", False), ("run", True), ("main", False)]]
    assert g.inferred_callers("job") == []  # only methods get inferred callers


def test_file_neighbors_and_pairs(tmp_path: Path) -> None:
    g = Graph(tiny_index(tmp_path))
    assert g.file_neighbors(["jobs/j.py"], hops=1, kinds=("calls", "instantiates"))[0] == "jobs/j.py"
    assert "lib/f.py" in g.file_neighbors(["jobs/j.py"], hops=1, kinds=("instantiates",))
    assert g.file_neighbors(["jobs/j.py"], hops=1, kinds=("instantiates",), keep=lambda f: not f.startswith("lib/")) == [
        "jobs/j.py"]
    assert g.file_pairs() == set()  # the only cross-file link is an instantiation of a class, not a method call


def test_sparse_worktree_and_snapshot(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "keep").mkdir(parents=True)
    (src / "skip").mkdir()
    (src / "keep" / "a.py").write_text("x = 1\n")
    (src / "skip" / "b.py").write_text("y = 2\n")
    run = lambda *a: subprocess.run(["git", "-C", str(src), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
    work = tmp_path / "wt"
    commit = cgb.sparse_worktree(src, work, "main", ["/keep/"])
    assert len(commit) == 40 and (work / "keep" / "a.py").exists() and not (work / "skip").exists()
    db = tiny_index(tmp_path)
    out = cgb.snapshot(db, tmp_path / "snap" / commit[:12])
    assert sqlite3.connect(out).execute("SELECT count(*) FROM nodes").fetchone()[0] == 6


def test_reach_follows_calls_and_optionally_instances(tmp_path: Path) -> None:
    g = Graph(tiny_index(tmp_path))
    assert g.reach(["main"], depth=5) == {"main": 0, "job": 1}
    assert g.reach(["main"], depth=5, via_instances=True) == {"main": 0, "job": 1, "m": 2, "inner": 3}
    assert set(g.file_ids("jobs/j.py")) == {"job", "main", "fj"}
