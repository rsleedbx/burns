"""who_reads: the no-build fallback (stdlib + pytest; needs git)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import blackbox as bb  # noqa: E402
import who_reads as wr  # noqa: E402

SH = """round() {
  cp "$PLAN" "$W/_plan.yaml" || exit 2
  cp "$W/_plan.yaml" "$W/plan-before.yaml"
  targets "$W/_plan.yaml" > "$W/targets.tsv"
  yq -r '.tables | keys | .[]' "$W/_plan.yaml" | head
  case $x in
    *) dbx fs cp "$W/local.yaml" "dbfs:$VOL/_plan.yaml" >/dev/null;;
  esac
  # the plan: _plan.yaml
}
"""
PY = '''"""Reads <volume>/_plan.yaml when there is one."""
import os

ROUTE_TAG = "lfc_medallion_route"


def plan(vol):
    if os.path.exists(f"{vol}/_plan.yaml"):
        with open(f"{vol}/_plan.yaml") as f:
            return f.read()


def write(vol, text):
    open(f"{vol}/_plan.yaml", "w").write(text)


def routes(tag=ROUTE_TAG):
    return tag
'''


def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "run.sh").write_text(SH)
    (r / "lib.py").write_text(PY)
    (r / "gold.sql").write_text("-- name: customer_orders\nSELECT 1;\n")
    (r / "README.md").write_text("Silver reads `_plan.yaml`.\n")
    return r


def where(found: dict, group: str) -> list[tuple[str, int, str]]:
    return [(h["path"], h["line"], h["function"]) for h in found[group]]


def test_each_site_in_its_group_with_its_function(tmp_path: Path) -> None:
    found = wr.who_reads("_plan.yaml", [repo(tmp_path)])
    assert where(found, "write") == [("lib.py", 14, "write"), ("run.sh", 2, "round"), ("run.sh", 7, "round")]
    assert where(found, "read") == [("lib.py", 8, "plan"), ("lib.py", 9, "plan"), ("run.sh", 3, "round"),
                                    ("run.sh", 5, "round")]
    assert where(found, "names") == [("run.sh", 4, "round")]     # a function of the script's own: unknown
    assert where(found, "comment") == [("lib.py", 1, ""), ("run.sh", 9, "round")]   # a docstring, a # line
    assert where(found, "doc") == [("README.md", 1, "")]


def test_a_constant_is_followed_one_hop_and_no_line_twice(tmp_path: Path) -> None:
    r = repo(tmp_path)
    found = wr.who_reads("lfc_medallion_route", [r])
    assert where(found, "constant") == [("lib.py", 4, "")]
    assert [(h["line"], h["via"]) for h in found["names"]] == [(17, "ROUTE_TAG")]
    again = wr.who_reads("ROUTE_TAG", [r])
    assert sorted(h["line"] for hits in again.values() for h in hits) == [4, 17]   # 17 once, not also via


def test_sql_header_lines_are_comments_and_found(tmp_path: Path) -> None:
    found = wr.who_reads("-- name:", [repo(tmp_path)])
    assert where(found, "comment") == [("gold.sql", 1, "")]


def test_callers_without_a_snapshot_falls_back(tmp_path: Path, monkeypatch, capsys) -> None:
    r = repo(tmp_path)
    monkeypatch.setattr(bb, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(bb, "load_config", lambda path=None: {"repos": {"mine": str(r)}})
    assert bb.main(["callers", "mine", "ROUTE_TAG"]) == 0
    out = capsys.readouterr()
    assert "falling back to who-reads" in out.err and "'ROUTE_TAG': 2 places" in out.out


def test_a_shell_statement_over_two_lines_is_read_whole(tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "edit.sh").write_text("plan_change() {\n  yq -i '.tables.a.silver = 1\n    | .tables.b.silver = 2' "
                               "\"$W/_plan.yaml\"\n}\n")
    assert ("edit.sh", 3, "plan_change") in where(wr.who_reads("_plan.yaml", [r]), "write")


def test_a_repo_not_in_repos_json_gets_defaults(tmp_path: Path, monkeypatch, capsys) -> None:
    r = repo(tmp_path)
    home = tmp_path / "rf"
    home.mkdir()
    (home / "seen-repos.json").write_text(json.dumps({"mine": str(r)}))
    monkeypatch.setenv("REUSE_FIRST_HOME", str(home))
    cfg = bb.repo_config("mine", {"repos": {}})
    assert cfg["path"] == str(r) and cfg["paths"][0] == "/*" and cfg["versions"] == []
    bb.repo_config("mine", {"repos": {}})
    assert capsys.readouterr().err.count("using defaults") == 1          # said once per run
    with pytest.raises(SystemExit):
        bb.repo_config("nowhere", {"repos": {}})


FACTS = [   # what the index's `find _plan.yaml --json` prints: one fact per line, one per sub-command it runs under
    {"process": "tools:a.py", "op": "read", "kind": "file", "target": "tools:_plan.yaml", "where": "laptop",
     "file": "tools:a.py", "line": 3, "func": "load", "branch": "add", "via": []},
    {"process": "tools:a.py", "op": "read", "kind": "file", "target": "tools:_plan.yaml", "where": "laptop",
     "file": "tools:a.py", "line": 3, "func": "load", "branch": "drop", "via": []},
    {"process": "tools:a.py", "op": "call", "kind": "process", "target": "ssh host", "where": "laptop",
     "file": "tools:a.py", "line": 9, "func": "go", "branch": "", "via": ["_plan.yaml:vm.address"]},
    {"process": "tools:_plan.yaml.py", "op": "run", "kind": "command", "target": "ls", "where": "laptop",
     "file": "tools:_plan.yaml.py", "line": 1, "func": "x", "branch": "", "via": []},   # only its process matches
    {"process": "tools:b.py", "op": "write", "kind": "file", "target": "tools:_plan.yaml", "where": "vm",
     "file": "tools:b.py", "line": 5, "func": "save", "branch": "", "via": []},
]


def fake_tools(tmp_path: Path, scoped: Path, exit_code: int = 0) -> Path:
    """A tools folder whose bin/idx prints FACTS and whose index scope names `scoped` as `mine`;
    reuse-first's repos.json points at both and sets it up as the io_index."""
    tools = tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    (tools / "idx").mkdir(parents=True)
    (tools / "idx/scope.yaml").write_text("repos:\n  mine:\n    paths:\n      - a.py\n  gone:\n    paths: []\nskip: []\n")
    out = tools / "facts.jsonl"
    out.write_text("".join(json.dumps(f) + "\n" for f in FACTS) + "not json\n")
    idx = tools / "bin/idx"
    idx.write_text(f"#!/bin/sh\necho \"$@\" > {tools}/args\ncat {out}\nexit {exit_code}\n")
    idx.chmod(0o755)
    home = tmp_path / "rf"
    home.mkdir(exist_ok=True)
    (home / "repos.json").write_text(json.dumps({"repos": {"tools": str(tools), "mine": str(scoped)},
                                                  "io_index": {"repo": "tools", "command": ["bin/idx", "io", "find"],
                                                               "scope": "idx/scope.yaml", "label": "idx"}}))
    return home


def test_index_scope_reads_the_repo_keys(tmp_path: Path) -> None:
    fake_tools(tmp_path, tmp_path)
    assert wr.index_scope(tmp_path / "tools", "idx/scope.yaml") == ["mine", "gone"]
    assert wr.index_scope(tmp_path / "nowhere", "idx/scope.yaml") == []


def test_the_index_answers_first_in_its_scope(tmp_path: Path, monkeypatch, capsys) -> None:
    r = repo(tmp_path)
    monkeypatch.setenv("REUSE_FIRST_HOME", str(fake_tools(tmp_path, r)))
    monkeypatch.delenv("WHO_READS_NO_INDEX", raising=False)
    facts, note = wr.index_facts("_plan.yaml", [(r / "sub").resolve()])   # a folder inside the repo counts
    assert note == ""
    assert [(f["op"], f["line"], f["direct"]) for f in facts] == [("write", 5, True), ("read", 3, True),
                                                                   ("call", 9, False)]
    assert facts[1]["branches"] == ["add", "drop"]                        # one site, its sub-commands merged
    assert (tmp_path / "tools/args").read_text().split() == ["io", "find", "_plan.yaml", "--json"]
    assert wr.main("_plan.yaml", [r]) == 0
    out = capsys.readouterr().out
    assert out.startswith("idx (parsed): 2 sites on it, 1 using a value read from it\non it\n  write")
    assert "load() [add, drop]" in out and "via _plan.yaml:vm.address" in out
    assert "\nwrite (" in out                                              # the text groups still follow


def test_the_index_is_not_asked_outside_its_scope_or_when_off(tmp_path: Path, monkeypatch) -> None:
    r = repo(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("REUSE_FIRST_HOME", str(fake_tools(tmp_path, other)))
    monkeypatch.delenv("WHO_READS_NO_INDEX", raising=False)
    assert wr.index_facts("_plan.yaml", [r.resolve()]) == ([], "")
    assert not (tmp_path / "tools/args").exists()
    monkeypatch.setenv("WHO_READS_NO_INDEX", "1")
    assert wr.index_facts("_plan.yaml", [other.resolve()]) == ([], "")


def test_a_failing_index_says_so_and_text_matches_still_print(tmp_path: Path, monkeypatch, capsys) -> None:
    r = repo(tmp_path)
    monkeypatch.setenv("REUSE_FIRST_HOME", str(fake_tools(tmp_path, r, exit_code=3)))
    monkeypatch.delenv("WHO_READS_NO_INDEX", raising=False)
    assert wr.main("_plan.yaml", [r]) == 0
    out = capsys.readouterr().out
    assert out.startswith("idx failed: exit 3\n") and "\nread (" in out


def test_no_index_configured_means_text_matches_only(tmp_path: Path, monkeypatch) -> None:
    r = repo(tmp_path)
    home = tmp_path / "rf"
    home.mkdir()
    (home / "repos.json").write_text(json.dumps({"repos": {"mine": str(r)}}))
    monkeypatch.setenv("REUSE_FIRST_HOME", str(home))
    monkeypatch.delenv("WHO_READS_NO_INDEX", raising=False)
    assert wr.index_config() is None and wr.index_facts("_plan.yaml", [r.resolve()]) == ([], "")
