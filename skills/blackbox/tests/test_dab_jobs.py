# Vendored copy of shared unit 'dab_jobs': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""Offline tests for the shared dab_jobs unit."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dab_jobs  # noqa: E402

def test_dab_jobs_resolves_tasks_targets_and_run_job(tmp_path: Path) -> None:
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "pipelines" / "land.sql").write_text("SELECT 1")
    (tmp_path / "nb.py").write_text("x = 1")
    (tmp_path / "resources").mkdir()
    (tmp_path / "databricks.yml").write_text(
        "include: [resources/*.yml]\nvariables: {cat: {default: dev_cat}}\n"
        "targets:\n  prod:\n    variables: {cat: prod_cat}\n    resources:\n      jobs:\n"
        "        land: {schedule: {pause_status: UNPAUSED}}\n        hub: {trigger: {pause_status: UNPAUSED}}\n")
    (tmp_path / "resources" / "jobs.yml").write_text(
        "resources:\n  jobs:\n    land:\n      name: '[x] land'\n      schedule: {quartz_cron_expression: '0 0 14 * * ?', "
        "timezone_id: UTC, pause_status: PAUSED}\n      timeout_seconds: 600\n      tasks:\n"
        "        - task_key: a\n          sql_task: {file: {path: ../pipelines/land.sql}, parameters: {catalog_name: '${var.cat}'}}\n"
        "        - task_key: b\n          depends_on: [{task_key: a}]\n          notebook_task: {notebook_path: '${workspace.file_path}/nb'}\n"
        "    hub:\n      trigger: {table_update: {table_names: ['${var.cat}.bronze.t']}, pause_status: PAUSED}\n"
        "      tasks:\n        - task_key: run\n          run_job_task: {job_id: '${resources.jobs.land.id}'}\n")
    js = {j.key: j for j in dab_jobs.jobs(dab_jobs.load_bundle(tmp_path, tmp_path / "databricks.yml"))}
    land, hub = js["land"], js["hub"]
    assert (land.when.schedule, land.when.paused, land.targets["prod"].paused) == ("0 0 14 * * ?", True, False)
    assert [(t.key, t.file, t.depends_on) for t in land.tasks] == [("a", "pipelines/land.sql", []), ("b", "nb.py", ["a"])]
    assert land.tasks[0].parameters == {"catalog_name": "dev_cat"} and land.timeout_s == 600
    assert hub.when.trigger == "table_update" and hub.when.trigger_detail == "dev_cat.bronze.t"
    assert hub.targets["prod"].trigger == "table_update" and hub.targets["prod"].paused is False  # pause only
    assert hub.targets["prod"].trigger_detail == "prod_cat.bronze.t" and hub.tasks[0].run_job == "land"
