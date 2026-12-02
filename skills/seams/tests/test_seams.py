"""seams: groups of what functions touch, mixed functions, concerns spread over files (stdlib + pytest)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REUSE = Path(__file__).resolve().parents[2] / "reuse"
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "scripts"), str(REUSE / "scripts")]
import seams  # noqa: E402


def _seam_repo(tmp_path):
    """Two files that each talk to the same API host on their own, one shared module, and a function mixing two jobs."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "shared.py").write_text(
        'def send(w, body):\n    return run(["databricks", "api", "post", "/api/2.1/x", "--json", body])\n'
        'def link(w, name):\n    return run(["databricks", "api", "get", "/api/2.1/x/" + name])\n')
    (pkg / "a.py").write_text(
        'import yaml\nfrom pkg import shared\nREST = "https://fevm.example.com/api"\n'
        'def load():\n    return yaml.safe_load(open("registry.yaml"))\n'
        'def deployments():\n    return http(REST + "/deployments")\n'
        'def delete(rid):\n    return http(REST + "/deployments/" + rid)\n'
        'def make(w):\n    reg = yaml.safe_load(open("registry.yaml"))\n    return shared.send(w, reg)\n'
        'def make_more(w):\n    return shared.link(w, "c")\n'
        'def ensure():\n    """Reads registry.yaml (a docstring touches nothing)."""\n    d = http(REST + "/x")\n'
        '    return yaml.safe_load(open("registry.yaml")), d\n')
    (pkg / "b.py").write_text(
        'import yaml\nfrom pkg import shared\nBASE = "https://fevm.example.com/api"\n'
        'def rows():\n    return http(BASE + "/deployments")\n'
        'def regs():\n    return yaml.safe_load(open("registry.yaml"))\n'
        'def use(w):\n    return shared.send(w, {})\n')
    return pkg


def test_seams_find_copies_shared_modules_and_mixed_functions(tmp_path):
    rows = seams.scan([_seam_repo(tmp_path)])
    g = seams.groups(rows)
    md = seams.render(rows, g, "t")
    spread = md.split("## Concerns spread over files")[1].split("## Shared modules")[0]
    assert "host:fevm.example.com" in spread                      # the same URL under two names, in two files
    assert "a.py" in spread and "b.py" in spread
    assert "lib:yaml" in spread or "file:registry.yaml" in spread  # each file loads the registry itself
    shared = md.split("## Shared modules")[1].split("## Mixed")[0]
    assert "mod:shared" in shared                                 # called from both: as intended
    mixed = md.split("## Mixed functions")[1].split("## Groups")[0]
    assert "pkg/a.py:ensure" in mixed                             # FEVM host + registry in one function


def test_seams_docstrings_touch_nothing(tmp_path):
    (tmp_path / "m.py").write_text('def f():\n    """See registry.yaml and https://x.example.com."""\n    return 1\n')
    (r,) = seams.scan([tmp_path / "m.py"])
    assert r["touches"] == set()


def test_seams_plan_before_the_code():
    rows = seams.plan_rows("""
        # name: what it needs
        upsert: workspace api
        grant: workspace api
        load_registry: registry.yaml
        items: registry.yaml
        connect: items, upsert, grant
        visit: fevm api, registry.yaml, workspace api
        create_ws: fevm api
        delete_ws: fevm api
    """)
    g = seams.groups(rows)
    place = {r["name"]: g["place"][r["id"]] for r in rows}
    assert len(set(map(tuple, (place[n] for n in ("upsert", "grant", "load_registry", "create_ws"))))) == 3
    assert len(place["visit"]) == 3          # one function doing three jobs
    assert len(place["connect"]) == 1        # touches nothing itself: the group of what it calls
    assert rows[4]["calls"] == {"items", "upsert", "grant"}


# ---- copied blocks (jscpd) ----


def touches(tmp_path, name: str, code: str) -> dict:
    """The rows seams reads from one file, by function name ((module level) for top-level code)."""
    f = tmp_path / name
    f.write_text(code)
    return {r["name"]: r["touches"] for r in seams.scan([f])}


def test_a_module_level_client_is_named_by_the_service_it_calls(tmp_path):
    got = touches(tmp_path, "c.py", (
        "from databricks.sdk import WorkspaceClient\nimport psycopg\n\nw = WorkspaceClient()\nDEBUG = False\n"
        "Row = dict[str, int]\n\n\ndef pg():\n    tok = w.postgres.generate_database_credential(endpoint='e').token\n"
        "    return psycopg.connect(password=tok)\n"))
    assert got["pg"] == {"lib:databricks.postgres", "lib:psycopg.connect"}   # not const:c.w, no flag, no type alias
    assert "(module level)" not in got   # only constants and a client at top level: nothing that does a job


def test_top_level_code_is_one_row_and_its_own_section(tmp_path):
    head = "from databricks.sdk import WorkspaceClient\nimport psycopg\n\nw = WorkspaceClient()\n"
    conn = "with psycopg.connect(password=w.postgres.generate_database_credential(endpoint='e').token) as c:\n" \
           "    c.execute('select 1')\n"
    app = "print(w.apps.get(name='x').url)\n"
    for n, body in (("a.py", conn + app), ("b.py", conn + app), ("c.py", conn), ("d.py", app)):
        (tmp_path / n).write_text(head + body + "\nif __name__ == '__main__':\n    print(1)\n")
    rows = seams.scan([tmp_path / n for n in ("a.py", "b.py", "c.py", "d.py")])
    assert {r["name"] for r in rows} == {"(module level)"}
    g = seams.groups(rows)
    md = seams.render(rows, g, "t")
    spread = md.split("## Concerns spread")[1].split("## Shared")[0]
    assert "(lib:databricks.postgres, lib:psycopg.connect)" in spread or \
        "(lib:psycopg.connect, lib:databricks.postgres)" in spread   # always used together: one concern
    assert spread.count("- **G") == 2   # the Lakebase connection, and the app lookup
    assert "## Mixed functions (0)" in md   # top-level code isn't a mixed function...
    assert "## Scripts that reach several concerns at top level (2)" in md   # ...it has its own section: a.py, b.py


def test_messages_docstring_commands_and_platform_basics_touch_nothing(tmp_path):
    got = touches(tmp_path, "m.py", (
        "import subprocess\nimport yaml\n\n\ndef f(spark):\n"
        '    """Runs `databricks jobs list`: run(["databricks", "jobs", "list"])."""\n'
        "    if not spark:\n        raise ValueError('vms.yaml has no aws.region')\n"
        "    print('see https://docs.example.com/x')\n    spark.sql('select 1')\n"
        "    return yaml.safe_load(open('/etc/x/registry.yaml'))\n"))
    assert got["f"] == {"file:registry.yaml"}   # the file it opens; not the message, the docstring, yaml or spark


def test_a_shell_script_in_a_string_still_counts(tmp_path):
    got = touches(tmp_path, "s.py", "def dump(run):\n    run(['ssh', 'h', 'sudo cat /root/hibernate/slot-meta.json.gz'])\n")
    assert "file:slot-meta.json" in got["dump"]


def test_a_shell_function_that_runs_python_reaches_that_module(tmp_path):
    got = touches(tmp_path, "run.sh", (
        '#!/usr/bin/env bash\nmsql() { python3 -I "$HERE/model-sql.py" "$@"; }\n'
        'silver() { uv run python -u -m lfc_log_silver.flowthrough --x; }\n'
        'say() { echo "python is fine.py"; }\n'))
    assert got["msql"] == {"mod:model-sql"} and got["silver"] == {"lib:lfc_log_silver"}
    assert got["say"] == set()


def test_an_apps_vocabulary_types_and_code_that_looks_like_a_file_are_no_jobs(tmp_path):
    got = touches(tmp_path, "v.py", (
        "import httpx\nimport psycopg\nfrom sqlalchemy import func, create_engine, Column\nfrom fastapi import APIRouter\n"
        "import anyio\n\n\ndef f(spark, url):\n    n = func.count(Column('x'))\n    anyio.sleep(1)\n"
        "    spark.conf.set('spark.sql.shuffle.partitions', '8')\n    print('see https://full-url')\n"
        "    try:\n        return psycopg.connect(url), create_engine(url), httpx.AsyncClient()\n"
        "    except httpx.TransportError:\n        return n, APIRouter()\n"))
    assert got["f"] == {"lib:psycopg.connect", "lib:sqlalchemy.create_engine", "lib:httpx"}


def test_calls_both_ways_between_two_shared_modules_callers_are_no_cycle():
    rows = [{"id": "a1", "file": "a.py", "name": "a1", "line": 1, "touches": {"mod:a"}, "calls": {"b1"}},
            {"id": "b1", "file": "b.py", "name": "b1", "line": 1, "touches": {"mod:b"}, "calls": {"a1"}}]
    g = seams.groups(rows)
    assert seams.counts(rows, g)["cycles"] == 0


def test_names_from_the_codes_own_module_stand_for_that_module(tmp_path):
    (tmp_path / "shared.py").write_text("class Run:\n    pass\n")
    (tmp_path / "user.py").write_text("from shared import Run, DbError\n\n\ndef go():\n    return Run(), DbError\n")
    rows = seams.scan([tmp_path / "shared.py", tmp_path / "user.py"])
    assert next(r for r in rows if r["name"] == "go")["touches"] == {"mod:shared"}


def test_an_api_path_keeps_its_service_and_shared_modules_are_not_mixing():
    assert seams._coarse("cmd:/api/2.0/sql/statements") == "api:/api/2.0/sql"
    assert seams._coarse("cmd:/api/deployments/x") == "api:/api/deployments"
    rows = [{"id": f"f{i}", "file": f"f{i}.py", "name": f"f{i}", "line": 1, "touches": {"mod:a", "mod:b"}, "calls": set()}
            for i in range(3)] + \
           [{"id": "g", "file": "g.py", "name": "g", "line": 1, "touches": {"mod:a"}, "calls": set()},
            {"id": "h", "file": "h.py", "name": "h", "line": 1, "touches": {"mod:b"}, "calls": set()}]
    g = seams.groups(rows)
    assert all(seams.outside(g, r) == [] for r in rows)   # calling two shared modules is composing


CONN = ("import psycopg\nfrom databricks.sdk import WorkspaceClient\n\nw = WorkspaceClient()\n\n\n"
        "def {name}(e):\n    tok = w.postgres.generate_database_credential(endpoint=e).token\n"
        "    return psycopg.connect(password=tok)\n")


def conn_repo(tmp_path, monkeypatch):
    """A git checkout where app.py and grants.py each build their own Lakebase connection."""
    monkeypatch.setattr(seams, "CACHE", tmp_path / "cache.json")
    monkeypatch.setattr(seams, "_MEM", None)
    r = tmp_path / "repo"
    (r / "app").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "app" / "app.py").write_text(CONN.format(name="pg"))
    (r / "app" / "grants.py").write_text(CONN.format(name="grant_conn"))
    (r / "app" / "other.py").write_text("def hello():\n    return 'hi'\n")
    subprocess.run(["git", "-C", str(r), "add", "."], check=True)
    return r


def test_nudge_says_when_an_edit_makes_a_third_file_do_the_job(tmp_path, monkeypatch):
    r = conn_repo(tmp_path, monkeypatch)
    f = r / "app" / "other.py"
    got = seams.nudge(seams.repo_scope(r), f, f.read_text() + "\n\n" + CONN.format(name="mine").split("\n\n\n")[1]
                      .replace("def mine", "import psycopg\nfrom databricks.sdk import WorkspaceClient\n"
                               "w = WorkspaceClient()\n\n\ndef mine"))
    (s,) = [x for x in got if x["kind"] == "spread"]
    assert s["function"] == "mine" and s["others"] == ["app/app.py", "app/grants.py"]
    assert s["owner"] == "app/app.py" and s["owner_functions"] == ["pg"]   # the function to call
    text = seams.nudge_text(got)
    assert "like 2 other files" in text and "Most of it is in app/app.py (pg)" in text
    assert seams.nudge(seams.repo_scope(r), f, f.read_text()) == []   # no change: nothing to say
    one = seams.nudge(seams.repo_scope(r), f, f.read_text(), min_other_files=3)
    assert one == []


def test_nudge_is_quiet_when_the_file_already_did_the_job(tmp_path, monkeypatch):
    r = conn_repo(tmp_path, monkeypatch)
    f = r / "app" / "grants.py"
    more = f.read_text() + "\n\ndef again(e):\n    return psycopg.connect(password=w.postgres.generate_database_credential(endpoint=e).token)\n"
    assert [x for x in seams.nudge(seams.repo_scope(r), f, more) if x["kind"] == "spread"] == []


def test_the_hook_tells_claude_once_per_session(tmp_path, monkeypatch, capsys):
    import io
    import json as js
    import seams_hook
    r = conn_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(seams_hook, "TOLD", tmp_path / "told.json")
    monkeypatch.delenv("SEAMS_HOOK_OFF", raising=False)
    new = r / "app" / "new.py"
    new.write_text(CONN.format(name="third"))
    ev = {"tool_name": "Write", "session_id": "s1", "tool_input": {"file_path": str(new), "content": "x"}}

    def run(e):
        monkeypatch.setattr(sys, "stdin", io.StringIO(js.dumps(e)))
        assert seams_hook.main() == 0
        out = capsys.readouterr().out
        return js.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
    assert "`third` in app/new.py reaches" in run(ev)
    assert run(ev) == ""                                   # said once this session
    assert run({**ev, "session_id": "s2"})                 # a new session hears it again
    test = r / "app" / "test_x.py"
    test.write_text(CONN.format(name="t"))
    assert run({**ev, "tool_input": {"file_path": str(test)}}) == ""   # tests left out
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert seams_hook.main() == 0 and capsys.readouterr().out == ""      # never in the way


def test_where_names_the_owner_and_counts_and_summary_agree(tmp_path, monkeypatch):
    r = conn_repo(tmp_path, monkeypatch)
    (r / "app" / "third.py").write_text(CONN.format(name="third"))
    rows = seams.scan(seams.repo_scope(r))
    assert seams.where(rows, "app/third.py", "third") == \
        "seams: lib:databricks.postgres, lib:psycopg.connect is mostly in app/app.py (pg)"
    assert seams.where(rows, "app/app.py", "pg").startswith("seams: owns ")
    assert seams.where(rows, "app/other.py", "hello") == ""   # no outside job
    c = seams.counts(rows, seams.groups(rows))
    assert c["spread"] == 1 and c["mixed"] == 0 and c["cycles"] == 0
    md = seams.summary(r)
    assert "| lib:databricks.postgres, lib:psycopg.connect | 3 | `app/app.py` (pg) |" in md


def test_links_and_common_file_names_are_not_concerns(tmp_path):
    got = touches(tmp_path, "r.py", (
        "import requests\nAPI = 'https://api.example.com/v1'\n\n\n"
        "def render(org):\n    return f'[repo](https://github.com/{org}/x) see README.md and SKILL.md'.upper()\n\n\n"
        "def fetch():\n    return requests.get('https://raw.example.org/a.csv' + API)\n\n\n"
        "def base():\n    return API + '/items'\n"))
    assert got["render"] == set()   # a link and two names every folder has
    assert {"host:raw.example.org", "host:api.example.com", "lib:requests.get"} <= got["fetch"]
    assert got["base"] == {"host:api.example.com"}   # an API base held in a constant counts without a request here


def test_a_change_to_the_rules_rescans_cached_files(tmp_path, monkeypatch):
    monkeypatch.setattr(seams, "CACHE", tmp_path / "cache.json")
    monkeypatch.setattr(seams, "_MEM", None)
    (tmp_path / "m.py").write_text("def f():\n    return open('registry.yaml')\n")
    assert seams.scan([tmp_path / "m.py"])[0]["touches"] == {"file:registry.yaml"}
    key = next(iter(seams._MEM))
    seams._MEM[key]["rows"][0]["touches"] = ["file:stale.yaml"]   # a row read under other rules...
    monkeypatch.setattr(seams, "RULES", "different")              # ...and the rules have changed since
    assert seams.scan([tmp_path / "m.py"])[0]["touches"] == {"file:registry.yaml"}


def test_a_declared_owner_wins(tmp_path, monkeypatch):
    r = conn_repo(tmp_path, monkeypatch)
    (r / "app" / "third.py").write_text(CONN.format(name="third"))
    (r / "layers.yaml").write_text("layers:\n  a:\n    may_use: []\nowners:\n  pg:\n    match: psycopg\\.connect\n"
                                   "    owners: [app.third]\n    why: one place\n")
    seams._DECLARED.clear()
    rows = seams.scan(seams.repo_scope(r))
    assert seams.where(rows, "app/app.py", "pg") == \
        "seams: lib:databricks.postgres, lib:psycopg.connect is mostly in app/third.py (third)"
    assert seams.where(rows, "app/third.py", "third").startswith("seams: owns ")
