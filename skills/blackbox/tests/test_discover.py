"""Offline tests for blackbox's discovery."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import discover  # noqa: E402

def unit(uid: str, fam: dict | None = None, reads=(), writes=(), own=()) -> discover.Unit:
    u = discover.Unit(uid, "job", "b.yml", reads=set(reads), writes=set(writes), own=set(own), files=set(own))
    u.families = Counter(fam or {})
    return u


def test_discover_clusters_by_shared_evidence_and_names_by_provider() -> None:
    units = [
        unit("land", writes={"bronze.raw_gmail_log"}, own={"pipelines/bronze/land.sql"}),
        unit("fetch", {"gmail": 5}, reads={"bronze.raw_gmail_log"}, writes={"bronze.raw_gmail_messages"}),
        unit("drive", {"drive": 5}, writes={"bronze.raw_drive_files"}),
        unit("drive2", {"drive": 3, "directory": 1}, writes={"bronze.raw_drive_files"}),
        unit("orchestrate"),
    ]
    units[-1].runs_jobs = {"land", "fetch", "drive"}
    boxes = {b.name: sorted(u.id for u in b.units) for b in discover.discover(units)}
    assert boxes["hub:orchestrate"] == ["orchestrate"]
    assert any(set(v) == {"drive", "drive2"} for v in boxes.values())
    assert any({"land", "fetch"} <= set(v) for v in boxes.values())
    mixed = [unit("a", {"gmail": 3}), unit("b", {"drive": 3}), unit("c", {"calendar": 2})]
    assert discover.name_cluster(mixed) == ("google-workspace", "rest")
    pinned = discover.discover([unit("x", {"gmail": 1}), unit("y")], {"pin": {"y": "mine"}})
    assert {b.name: b.how for b in pinned}["mine"] == Counter({"override": 1})


def test_route_matching_aligns_from_the_end_and_needs_a_distinctive_segment() -> None:
    seg = discover.path_segments
    client = seg("{config['Bundle_api_url']}/account-context-bundles/{urllib.parse.quote(account_id)}")
    assert client == ["account-context-bundles", "*"]
    assert discover.route_match(client, seg("/account-context-bundles/{account_id:path}")) == 1
    assert discover.route_match(seg("https://x.com/api/v1/crm/tracked_accounts"), seg("/v1/crm/tracked_accounts")) == 3
    assert discover.route_match(seg("/api/4.0/mlflow/traces/{p}/info"), seg("/api/mcp/info")) == 0  # only generic words
    assert discover.route_match(seg("/a/b"), seg("/a/c")) == 0
    assert discover.route_match(seg("{api_base}/pages"), seg("/files/:fileId/pages")) == 0  # one short word only
    assert discover.PLATFORM_PATH.search("{host}/api/2.0/preview/scim/v2/Me")


def test_package_units_split_until_no_group_is_too_big() -> None:
    files = [f"backend/{p}/m{i}.py" for p in ("tools", "integrations", "auth") for i in range(4)] + ["README.md"]
    groups = discover.package_units(files)
    assert set(groups) == {"backend/tools", "backend/integrations", "backend/auth"}
    assert all(len(v) == 4 for v in groups.values())


def test_logical_table_drops_environment_suffixes() -> None:
    assert discover.logical_table("uco_dev.uco_suggested_updates") == "uco.uco_suggested_updates"
    assert discover.logical_table("public.program_use_case_suggestions") == "public.program_use_case_suggestions"
    assert discover.logical_table("bronze.raw_x_staging") == "bronze.raw_x"


def test_an_import_of_a_package_another_system_defines_links_them() -> None:
    def system(name, imports, packages):
        return discover.System(name, [name], [], [], [], {}, {}, Counter(), imports, packages)
    tools = system("tools", [
        {"file": "lfc_applier/scale.py", "line": 7, "module": "lfc_log_silver.silver", "top": "lfc_log_silver", "box": "applier"},
        {"file": "lfc_applier/scale.py", "line": 8, "module": "lfc_applier.skills", "top": "lfc_applier", "box": "applier"},
        {"file": "lfc_applier/x.py", "line": 1, "module": "json", "top": "json", "box": "applier"},
    ], {"lfc_applier": {"applier"}})
    tests = system("tests", [], {"lfc_log_silver": {"silver"}, "lfc_change_source": {"change"}})
    got = [x for x in discover.system_links([tools, tests]) if x["kind"] == "import"]
    assert [(x["from"], x["from box"], x["to"], x["to box"]) for x in got] == [("tools", "applier", "tests", "silver")]
    assert got[0]["evidence"] == "lfc_log_silver.silver (lfc_applier/scale.py:7)"   # its own and the standard library: no link


def test_packages_and_imports_are_scanned(tmp_path: Path) -> None:
    import faces
    (tmp_path / "skills/a/scripts/pkg_a/sub").mkdir(parents=True)
    (tmp_path / "skills/a/scripts/pkg_a/__init__.py").write_text("")
    (tmp_path / "skills/a/scripts/pkg_a/sub/__init__.py").write_text("")
    (tmp_path / "tool.py").write_text("import os\nfrom pkg_a.sub import x\nfrom . import y\n")
    sub = "skills/a/scripts/pkg_a/sub/m.py"
    (tmp_path / sub).write_text("from . import n\nfrom ..core import k\nfrom ... import too_far\n")
    assert faces.scan_packages(tmp_path) == [{"package": "pkg_a", "file": "skills/a/scripts/pkg_a/__init__.py"}]
    assert [(i["module"], i["top"], i["line"]) for i in faces.scan_imports(tmp_path, ["tool.py"])] == [
        ("os", "os", 1), ("pkg_a.sub", "pkg_a", 2)]           # tool.py is in no package: its relative import is left out
    assert faces.scan_imports(tmp_path, ["tool.py"])[1]["names"] == "x"
    assert [(i["module"], i["names"], i["relative"]) for i in faces.scan_imports(tmp_path, [sub])] == [
        ("pkg_a.sub", "n", 1), ("pkg_a.core", "k", 2)]        # resolved in its package; climbing out of it: left out


def test_a_script_run_by_path_links_to_the_system_that_has_it(tmp_path: Path) -> None:
    import faces
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/run.sh").write_text(
        'bash ~/github/tests/skills/zb/scripts/debezium-zerobus.sh\n'
        'python3 -I "$HERE/../scripts/compare.py" a\n'
        'echo not-a-run.py\n'
        '# bash commented.sh\n'
        'x=$(scripts/check.sh)\n')
    (tmp_path / "bin/call.py").write_text('subprocess.run(["bash", f"{root}/skills/zb/scripts/debezium-zerobus.sh"])\n')
    calls = faces.scan_script_calls(tmp_path, faces.scan_scripts(tmp_path))
    assert [(c["file"], c["line"], c["tail"], c["action"]) for c in calls] == [
        ("bin/call.py", 1, "skills/zb/scripts/debezium-zerobus.sh", "runs"),
        ("bin/run.sh", 1, "github/tests/skills/zb/scripts/debezium-zerobus.sh", "runs"),
        ("bin/run.sh", 2, "scripts/compare.py", "runs"), ("bin/run.sh", 5, "scripts/check.sh", "runs")]

    def system(name, scripts, calls):
        return discover.System(name, [name], [], [], [], {}, {}, Counter(), [], {}, scripts, calls)
    tools = system("tools", {"bin/run.sh": "applier", "scripts/check.sh": "applier"}, [
        {"file": "bin/run.sh", "line": 1, "path": "skills/zb/scripts/debezium-zerobus.sh", "tail": "skills/zb/scripts/debezium-zerobus.sh", "box": "applier"},
        {"file": "bin/run.sh", "line": 5, "path": "scripts/check.sh", "tail": "scripts/check.sh", "box": "applier"},
        {"file": "bin/run.sh", "line": 6, "path": "lib.sh", "tail": "lib.sh", "box": "applier"}])
    tests = system("tests", {"skills/zb/scripts/debezium-zerobus.sh": "zerobus", "skills/x/scripts/check.sh": "x",
                             "skills/a/lib.sh": "a", "skills/b/lib.sh": "b"}, [])
    got = [x for x in discover.system_links([tools, tests]) if x["kind"] == "runs"]
    assert [(x["from box"], x["to box"]) for x in got] == [("applier", "zerobus")]   # its own check.sh; lib.sh: two there


def test_built_paths_actions_and_shell_variables(tmp_path: Path) -> None:
    import faces
    (tmp_path / "skills/f/scripts").mkdir(parents=True)
    (tmp_path / "skills/f/scripts/fanin.py").write_text(
        "import subprocess\n"
        "FILES = ['skills/zb/scripts/' + f for f in ('silver.py', 'helpers.py')]\n"
        "def deploy(w, folder):\n"
        "    for f in FILES:\n"
        "        w.workspace.upload(folder + '/x', open(f).read())\n"
        "    spec = {'libraries': [{'file': {'path': folder + '/silver.py'}}]}\n"
        "    subprocess.run(['bash', 'skills/zb/scripts/run.sh'])\n")
    (tmp_path / "skills/f/scripts/test.sh").write_text(
        'HERE=$(cd "$(dirname "$0")" && pwd)\n'
        'SK=${SKILLS:-$HERE/../..}\n'
        'bash "$SK/zb/scripts/run.sh"\n'
        'python3 -I "$HERE/compare.py"\n'
        'databricks workspace import --file "$HERE/silver.py" /W/silver.py\n'
        'cat "$HERE/notes.py"\n')
    calls = faces.scan_script_calls(tmp_path, faces.scan_scripts(tmp_path))
    py = {(c["path"], c["action"]) for c in calls if c["file"].endswith(".py")}
    assert ("skills/zb/scripts/helpers.py", "reads") in py   # the built list: its loop opens each one, so it reads them
    assert ("skills/zb/scripts/silver.py", "reads") in py    # open(f): the loop variable, evaluated
    assert ("{folder}/silver.py", "deploys") in py                           # a pipeline spec's path
    assert ("skills/zb/scripts/run.sh", "runs") in py                         # a subprocess list starting with bash
    sh = {(c["resolved"], c["action"]) for c in calls if c["file"].endswith(".sh")}
    assert sh == {("skills/zb/scripts/run.sh", "runs"), ("skills/f/scripts/compare.py", "runs"),
                  ("skills/f/scripts/silver.py", "deploys"), ("skills/f/scripts/notes.py", "reads")}   # variables put in


def test_actions_through_parameters_constants_shell_functions_and_sourced_files(tmp_path: Path) -> None:
    import faces
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/vm.py").write_text(
        "import subprocess\n"
        "SCRIPTS = ('slot.sh', 'disk.sh')\n"
        "def push(ssh, path):\n"
        "    subprocess.run(['scp', path, 'vm:'])\n"                    # scp: not a runner; names
        "    subprocess.check_call(['bash', path])\n"                   # runs: the parameter's action
        "def install(ssh):\n"
        "    for s in SCRIPTS:\n"
        "        push(ssh, f'skills/vm/scripts/{s}')\n"                  # through push(): runs
        "def pack(sdir):\n"
        "    return {s: (sdir / s).read_text() for s in ('a.sh',)}\n"
        "def setup():\n"
        "    push(None, 'skills/vm/scripts/setup.sh')\n")
    (tmp_path / "lib/env.sh").write_text('SK=skills\n')
    (tmp_path / "lib/go.sh").write_text(
        '. "$(dirname "$0")/env.sh"\n'
        'run_it() {\n'
        '  bash "$1/scripts/$2.sh"\n'
        '}\n'
        'run_it "$SK/zb" load\n')
    calls = faces.scan_script_calls(tmp_path, faces.scan_scripts(tmp_path))
    py = {(c["path"], c["action"]) for c in calls if c["file"] == "lib/vm.py"}
    assert ("skills/vm/scripts/setup.sh", "runs") in py                       # a path passed to a helper
    assert {("skills/vm/scripts/slot.sh", "runs"), ("skills/vm/scripts/disk.sh", "runs")} <= py   # a loop over a constant
    sh = {(c["line"], c["resolved"], c["action"]) for c in calls if c["file"] == "lib/go.sh"}
    assert (5, "skills/zb/scripts/load.sh", "runs") in sh    # the function's $1 and $2, and SK from the sourced env.sh
