"""reuse: the index, its similarity rule, find and shared copies (stdlib + pytest; needs git)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reuse_index as ri  # noqa: E402
import vendor  # noqa: E402

ME_A = '''def current_user(profile: str) -> tuple[str, str, str]:
    """(givenName, familyName, userName) from `databricks current-user me`."""
    out = subprocess.run(["databricks", "current-user", "me", "--profile", profile, "-o", "json"],
                         capture_output=True, text=True, check=True).stdout
    me = json.loads(out)
    return (me.get("name") or {}).get("givenName", ""), me.get("userName", "")
'''
ME_B = '''def _me(run=subprocess.run) -> dict:
    out = run(["databricks", "current-user", "me", "-o", "json"], capture_output=True, text=True)
    if out.returncode != 0:
        err = out.stderr.strip()
        raise DbError(f"current-user me failed: {err}")
    return json.loads(out.stdout)
'''
LOAD_A = "def load(root):\n    f = root / CATALOG\n    return yaml.safe_load(f.read_text()) if f.exists() else {'records': []}\n"
LOAD_B = "def load(root):\n    f = root / TESTED\n    return yaml.safe_load(f.read_text()) if f.exists() else {'records': []}\n"
SAVE = "def save(root, data):\n    (root / CATALOG).write_text(HEADER + yaml.safe_dump(data, sort_keys=False))\n"
ENUM = '''def badge(status: str) -> str:
    states = ["provisioning", "deploying", "pending", "failed"]
    if status in states:
        return "yellow"
    if status == "ready":
        return "green"
    return "grey"
'''


def row(src: str, path: str = "a.py", repo: str = "r") -> dict:
    f = ri.functions(src, path)[0]
    return ri.row_of(repo, "/r", path, f)


def score(a: str, b: str, rows_for_idf: list[dict] | None = None):
    fa, rb = ri.functions(a, "x.py")[0], row(b)
    idf = ri.idf_table(rows_for_idf or [rb, row(a, "x.py")])
    return ri.pair_score(fa["name"], ri.tokens(fa["body"]) - {fa["name"]}, ri.effects(fa["body"]), rb,
                         idf, ri.thresholds(), (fa["lines"], rb["lines"]))


def test_same_command_in_different_words_matches() -> None:
    got = score(ME_A, ME_B)
    assert got and "databricks current-user me" in got[1]


def test_short_copies_match_and_short_unlike_ones_dont() -> None:
    assert score(LOAD_A, LOAD_B)[1] == "body, short"  # type: ignore[index]
    assert score(LOAD_A, SAVE) is None


ME_SHORT = '''def whoami(profile):
    out = subprocess.run(["databricks", "current-user", "me", "--profile", profile, "-o", "json"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["userName"]
'''
DOC_ONLY = '''def describe(body: str) -> set[str]:
    """Like run(["databricks", "current-user", "me", "-o", "json"]) -> cmd:databricks current-user me."""
    out = set()
    for w in body.split():
        out.add(w.lower())
    return out
'''


def test_a_short_wrapper_of_the_same_command_matches() -> None:
    got = score(ME_SHORT, ME_B)
    assert got and "databricks current-user me" in got[1]


def test_a_command_in_a_docstring_is_not_an_effect() -> None:
    body = ri.functions(DOC_ONLY, "d.py")[0]["body"]
    assert not any(e.startswith("cmd:") for e in ri.effects(body))
    assert score(DOC_ONLY, ME_B) is None


def test_a_list_of_states_is_not_a_command() -> None:
    assert "cmd:provisioning deploying pending" not in ri.effects(ENUM)
    assert "cmd:databricks current-user me" in ri.effects(ME_B)
    assert "cmd:/api/2.0/sql/statements" in ri.effects('x = call("/api/2.0/sql/statements")')
    assert not any(e.startswith("cmd:") for e in ri.effects('p = "/src/test/"'))


def test_boilerplate_never_matches() -> None:
    main = "def main():\n" + "".join(f"    step{i}()\n" for i in range(8))
    assert score(main, main) is None


def test_functions_from_python_ts_and_shell() -> None:
    assert [f["name"] for f in ri.functions(ME_A + ME_B, "a.py")] == ["current_user", "_me"]
    ts = "export async function fetchUser(id: string) {\n  return api(`/u/${id}`);\n}\nconst add = (a, b) => {\n  return a + b;\n};\n"
    assert [f["name"] for f in ri.functions(ts, "a.ts")] == ["fetchUser", "add"]
    sh = "log() {\n  echo \"$@\"\n}\nfunction die {\n  exit 1\n}\n"
    assert [f["name"] for f in ri.functions(sh, "a.sh")] == ["log", "die"]


def git_repo(tmp: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    return tmp


def reuse_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An index of one repo (repo/lib.py) in tmp_path, with every cache, config and master there."""
    cache, shared = tmp_path / "cache", tmp_path / "shared"
    monkeypatch.setattr(ri, "CACHE", cache)
    monkeypatch.setattr(ri, "INDEX", cache / "index.json")
    monkeypatch.setattr(vendor, "MASTER", shared)
    monkeypatch.setattr(vendor, "REGISTRY", shared / "registry.json")
    repo = git_repo(tmp_path / "repo")
    (repo / "lib.py").write_text("import json, subprocess\n\n" + ME_B)
    monkeypatch.setattr(ri, "CONFIG", tmp_path / "repos.json")
    monkeypatch.setattr(ri, "HOME", tmp_path / "home")
    monkeypatch.setattr(ri, "SEEN", tmp_path / "home" / "seen-repos.json")
    monkeypatch.setattr(ri, "BIG", tmp_path / "home" / "big-repos.json")
    (tmp_path / "repos.json").write_text(json.dumps({"repos": {"repo": str(repo)}}))
    ri.build()
    return repo




@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return reuse_env(tmp_path, monkeypatch)


def test_vendor_states_sync_and_promote(env: Path) -> None:
    src = env / "unit.py"
    src.write_text("#!/usr/bin/env python3\nVALUE = 1\n")
    vendor.register("u", [src], "")
    vendor.add(env, "u", "v")
    copy = env / "v" / "unit.py"
    lines = copy.read_text().splitlines()
    assert lines[0].startswith("#!") and vendor.MARK in lines[1]  # header after the shebang
    assert [c["state"] for c in vendor.status(env)] == ["current"]
    (vendor.MASTER / "u" / "unit.py").write_text("#!/usr/bin/env python3\nVALUE = 2\n")
    assert [c["state"] for c in vendor.status(env)] == ["stale"]
    vendor.sync(env)
    assert "VALUE = 2" in copy.read_text() and vendor.status(env)[0]["state"] == "current"
    copy.write_text(copy.read_text().replace("VALUE = 2", "VALUE = 3"))
    assert vendor.status(env)[0]["state"] == "drift"
    assert vendor.sync(env)[0]["state"] == "drift"  # not overwritten without --force
    vendor.promote(env, "v/unit.py")
    assert "VALUE = 3" in (vendor.MASTER / "u" / "unit.py").read_text()
    assert vendor.status(env)[0]["state"] == "current"


def test_a_monorepo_is_not_indexed(env: Path, tmp_path: Path, monkeypatch) -> None:
    big = git_repo(tmp_path / "big")
    (big / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(big), "add", "."], check=True)
    monkeypatch.setattr(ri, "MAX_REPO_FILES", 0)
    assert ri.remember_repo(big) is None and ri.seen_repos() == {}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted again")))
    assert ri.remember_repo(big) is None  # remembered as too big: not counted again


def test_a_unit_can_be_a_skill_folder(env: Path) -> None:
    skill = env / "src-skill"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n\n# S\n")
    (skill / "scripts" / "s.py").write_text("print(1)\n")
    vendor.register("s", [skill / "SKILL.md", skill / "scripts" / "s.py"], "", base=skill)
    assert sorted(vendor.registry()["units"]["s"]["files"]) == ["SKILL.md", "scripts/s.py"]
    vendor.add(env, "s", ".claude/skills/s")
    md = (env / ".claude/skills/s/SKILL.md").read_text().splitlines()
    assert md[:4] == ["---", "name: s", "description: d", "---"]  # front matter first: still a skill
    assert md[4].startswith("<!-- " + vendor.MARK)
    assert (env / ".claude/skills/s/scripts/s.py").read_text().startswith("# " + vendor.MARK)
    assert {c["state"] for c in vendor.status(env)} == {"current"}


SKILL_MD = """---
name: chrome-session
description: >-
  Open a page signed in as the user: copy the host's cookies from Chrome over its DevTools port
  into Playwright's headless browser.
---

# Chrome session
"""


def test_skill_front_matter_with_a_folded_description() -> None:
    assert ri.skill_of(SKILL_MD) == ("chrome-session", "Open a page signed in as the user: copy the host's cookies "
                                     "from Chrome over its DevTools port into Playwright's headless browser.")
    assert ri.skill_of("# no front matter\n") is None


def test_skills_are_indexed_apart_from_functions(env: Path) -> None:
    (env / ".claude/skills/chrome-session").mkdir(parents=True)
    (env / ".claude/skills/chrome-session/SKILL.md").write_text(SKILL_MD)
    data = ri.build()
    assert [r["name"] for r in ri.all_rows(data, "skill")] == ["chrome-session"]
    assert "chrome-session" not in [r["name"] for r in ri.all_rows(data)]  # never compared as code


def test_find_searches_the_code_too(env: Path) -> None:
    rows = ri.all_rows(ri.build())
    assert [r["name"] for _, r in ri.find(["DbError"], rows)] == ["_me"]  # a word only its code has


def test_find_a_quoted_phrase_is_its_words(env: Path) -> None:
    rows = ri.all_rows(ri.build())
    assert [r["name"] for _, r in ri.find(["DbError"], rows)] == [r["name"] for _, r in ri.find(["DbError "], rows)]
    assert ri.find(["DbError zzunknown"], rows), "a phrase with one word that matches still finds"


def test_vendor_add_records_an_absolute_dest_relative_to_the_repo(env: Path) -> None:
    src = env / "helper.py"
    src.write_text("def helper():\n    return 1\n")
    vendor.register("helper", [src], "a test unit")
    done = vendor.add(env, "helper", str(env / "pkg" / "vendored"))
    assert done == [str(Path("pkg") / "vendored" / "helper.py")]
    assert vendor.manifest(env)["copies"][0]["dest"] == "pkg/vendored/helper.py"
    try:
        vendor.add(env, "helper", "/somewhere/else")
    except SystemExit as e:
        assert "isn't inside" in str(e)
    else:
        raise AssertionError("an absolute dest outside the repo must be refused")


GOLD_SQL = """-- name: customer_orders
-- cluster_by: tier
-- order_lines (gold): every line as of the planning date
CREATE OR REFRESH MATERIALIZED VIEW ${catalog}.${gold_schema}.order_lines
COMMENT 'Order lines of every division, open or received'
AS SELECT 1;

CREATE OR REFRESH MATERIALIZED VIEW on_time AS SELECT 2;
"""
SCHEMA_YAML = """# tpch: TPC-H in statschema's canonical format
version: "1.0"
signals:
  - name: lineitem_lateness
    target: "lineitem: late when l_receiptdate > l_commitdate"
    parameters: [commit, jitter]
tables:
  - name: lineitem
    role: fact
    columns:
      - name: l_orderkey
        type: long
"""
REF_MD = "# Any TPC model as several sources\n\nIntro.\n\n## Lead times\n\nEach source has its own lead times.\n"


def test_sql_yaml_and_reference_pages_are_found_but_never_compared(env: Path) -> None:
    (env / "gold.sql").write_text(GOLD_SQL)
    (env / "tpch.yaml").write_text(SCHEMA_YAML)
    (env / "references").mkdir()
    (env / "references/sources.md").write_text(REF_MD)
    (env / "README.md").write_text("# not a reference page\n")
    data = ri.build()
    every = ri.all_rows(data, "any")
    by = {(r.get("kind", "function"), r["name"]) for r in every}
    assert {("sql", "gold"), ("sql", "order_lines"), ("sql", "on_time"), ("yaml", "tpch"),
            ("yaml", "lineitem_lateness"), ("yaml", "lineitem"), ("doc", "Lead times")} <= by
    assert "l_orderkey" not in {n for _, n in by}            # a nested column is a word, not an item
    assert not any(r["path"] == "README.md" for r in every)  # only references/ and docs/ pages
    assert {r["name"] for r in ri.all_rows(data)} == {"_me"}  # artifacts are never compared as code
    lines = {r["name"]: r for r in every}
    assert lines["order_lines"]["doc"].startswith("MATERIALIZED VIEW: name: customer_orders")  # header included
    assert "order_lines (gold)" in lines["order_lines"]["doc"]
    assert lines["on_time"]["doc"] == "MATERIALIZED VIEW: "                # no comment of its own
    assert "Order lines of every division" in lines["order_lines"]["doc"]
    assert lines["gold"]["doc"].startswith("name: customer_orders cluster_by: tier")
    assert lines["lineitem_lateness"]["doc"] == "signals: target: lineitem: late when l_receiptdate > l_commitdate"
    assert lines["lineitem"]["doc"] == "tables: role: fact"
    top = [r["name"] for _, r, _ in ri.find_grouped(["late", "signals"], data)]
    assert top[0] == "lineitem_lateness"


def test_find_shows_a_file_once_across_worktrees(env: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "-C", str(env), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"],
                   check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(env), "worktree", "add", "-q", "-b", "feature", str(wt)], check=True)
    (wt / "signals.py").write_text("def model_sources(x):\n    y = x\n    return y + DbErrorSignal\n")
    cfg = json.loads(ri.CONFIG.read_text())
    cfg["repos"]["wt"] = str(wt)
    ri.CONFIG.write_text(json.dumps(cfg))
    data = ri.build()
    me = [(r["root"], note) for _, r, note in ri.find_grouped(["DbError"], data) if r["name"] == "_me"]
    assert me == [(str(env), "also on feature")]                       # once, from the main checkout
    sig = [note for _, r, note in ri.find_grouped(["model_sources"], data) if r["name"] == "model_sources"]
    assert sig == ["only on feature; uncommitted"]


def test_module_constants_and_skill_sections_are_found(env: Path) -> None:
    (env / "merge.py").write_text('ROUTE_TAG = "lfc_medallion_route"\nlimit = 3\nDEBUG = True\n')
    (env / "skills/s").mkdir(parents=True)
    (env / "skills/s/SKILL.md").write_text("---\nname: s\ndescription: a skill\n---\n\n# S\n\n"
                                          "## Switching a table between the routes\n\nTag it.\n")
    data = ri.build()
    every = {(r.get("kind"), r["name"]): r for r in ri.all_rows(data, "any")}
    assert every[("const", "ROUTE_TAG")]["doc"] == "= 'lfc_medallion_route'"
    assert ("const", "limit") not in every and ("const", "DEBUG") not in every   # lower case, a bool
    assert every[("doc", "Switching a table between the routes")]["line"] == 8
    assert ("skill", "s") in every
    assert next(r["name"] for _, r, _ in ri.find_grouped(["lfc_medallion_route"], data)) == "ROUTE_TAG"
    assert {r["name"] for r in ri.all_rows(data)} == {"_me"}                    # still never compared as code


def test_find_code_only_keeps_pages_out_before_the_top_n(env: Path) -> None:
    (env / "docs").mkdir()
    for i in range(3):   # pages that name every word, ranked above the function
        (env / f"docs/p{i}.md").write_text(f"# Snapshot qbc pipeline position {i}\n\nThe snapshot qbc pipeline.\n")
    (env / "qbc.py").write_text('def snapshot(pipeline):\n    """The qbc snapshot pipeline at a position."""\n'
                                "    return pipeline\n")
    data = ri.build()
    words = ["snapshot", "qbc", "pipeline", "position"]
    assert "snapshot" not in [r["name"] for _, r, _ in ri.find_grouped(words, data, n=3)]
    code = ri.find_grouped(words, data, n=3, kinds={"function", "const", "sql"})
    assert [r["name"] for _, r, _ in code] == ["snapshot"]


def test_find_ranks_a_named_match_over_code_that_holds_every_word(env: Path, tmp_path: Path) -> None:
    loop = "counts() {\n" + "\n".join(f"  echo classify role fact dimension {i}" for i in range(40)) + "\n}\n"
    (env / "harness.sh").write_text(loop)
    (env / "roles.py").write_text('def classify(table):\n    """Each table\'s role: fact or dimension."""\n'
                                  "    role = 'fact'\n    return role\n")
    data = ri.build()
    got = [(r["name"], s) for s, r, _ in ri.find_grouped(["classify", "role", "fact", "dimension"], data, show_all=True)]
    assert got[0][0] == "classify" and dict(got)["counts"] == 4      # code-only hits, no bonus for every word
    floored = [r["name"] for _, r, _ in ri.find_grouped(["classify", "role", "fact", "dimension"], data)]
    assert "counts" not in floored                                    # under 40% of the top score


def test_find_by_repo_and_the_repo_you_are_in_first(env: Path, tmp_path: Path) -> None:
    other = git_repo(tmp_path / "other")
    (other / "gold.sql").write_text("-- gold: one view\nCREATE VIEW gold_orders AS SELECT 1;\n")
    (env / "gold.sql").write_text("-- gold: one view\nCREATE VIEW gold_orders AS SELECT 1;\n")
    cfg = json.loads(ri.CONFIG.read_text())
    cfg["repos"]["other"] = str(other)
    ri.CONFIG.write_text(json.dumps(cfg))
    data = ri.build()
    assert {r["repo"] for _, r, _ in ri.find_grouped(["gold_orders"], data, repos=["other"])} == {"other"}
    assert next(r["repo"] for _, r, _ in ri.find_grouped(["gold_orders"], data, here=other)) == "other"
    assert next(r["repo"] for _, r, _ in ri.find_grouped(["gold_orders"], data, here=env)) == "repo"


SHELL_FUNCS = r"""round() { # round <n>: model-sql.py's changes for round n
  for i in 1 2; do echo "${i}"; done; use 1; }
err_of() { awk -F'\t' -v t="$1" '$1 == t { print $2 }' "$ERRF"; }
counts() { # the rows (MySQL quotes with backticks)
  yq -r '.tables[].name' x | awk -v q="$(case $S in (mysql) echo '`';; (*) echo '"';; esac)" '{printf "%c", q}'
}
top=1
"""


def test_shell_functions_end_at_their_own_brace() -> None:
    got = {f["name"]: (f["line"], f["line"] + f["lines"] - 1) for f in ri.functions(SHELL_FUNCS, "x.sh")}
    # an apostrophe in a comment, a one-line awk program's braces, quoting inside $( ) in "..."
    assert got == {"round": (1, 2), "err_of": (3, 3), "counts": (4, 6)}


def test_a_checkout_that_is_gone_is_forgotten(env: Path, tmp_path: Path) -> None:
    ri.SEEN.parent.mkdir(parents=True, exist_ok=True)
    ri.SEEN.write_text(json.dumps({"gone": str(tmp_path / "removed-worktree"), "here": str(env)}))
    ri.build()
    assert json.loads(ri.SEEN.read_text()) == {"here": str(env)}




def test_toolbox_counts_defaults_and_second_ways_and_find_names_the_default(env: Path, tmp_path: Path) -> None:
    import toolbox
    other = git_repo(tmp_path / "other")
    (other / "cli.py").write_text("import typer\n")
    (env / "a.py").write_text("import argparse\n")
    (env / "tests").mkdir()
    (env / "tests" / "test_a.py").write_text("import typer\n")   # tests aren't counted
    (env / ".claude").mkdir()
    (env / ".claude" / "toolbox.json").write_text(json.dumps({"repos": ["other"], "jobs": [
        {"job": "command-line arguments", "default": "argparse", "match": ["^import argparse"],
         "also": {"typer": ["^import typer"]}}]}))
    (tmp_path / "repos.json").write_text(json.dumps({"repos": {"repo": str(env), "other": str(other)}}))
    [box] = toolbox.toolboxes(["other"])   # found by a repo it covers
    assert box["repo"] == "repo" and box["repos"] == ["repo", "other"]
    assert box["roots"] == {"repo": env, "other": other}
    assert toolbox.counts(box) == [{"job": "command-line arguments", "default": "argparse", "default_files": 1,
                                    "also": {"typer": ["other:cli.py"]}}]
    assert toolbox.defaults_for(["parse", "arguments"]) == [("repo", "command-line arguments", "argparse")]
    assert toolbox.defaults_for(["http"]) == []
    (env / ".claude" / "toolbox.json").write_text("{not json")
    [box] = toolbox.toolboxes()
    assert box["error"] and box["jobs"] == [] and "toolbox.json" in toolbox.table(box)


def test_a_malformed_toolbox_job_is_the_files_error_not_a_crash(env: Path) -> None:
    import toolbox
    (env / "toolbox.json").write_text(json.dumps({"jobs": [{"job": "http"}]}))   # no default
    [box] = toolbox.toolboxes()
    assert "job 1 needs" in box["error"] and toolbox.defaults_for(["http"]) == []
