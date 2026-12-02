# Vendored copy of shared unit 'dab_jobs': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""Databricks Asset Bundle jobs, read from a checkout: what each job runs, when, with which parameters, per target.

    from dab_jobs import find_bundles, load_bundle, jobs
    for yml in find_bundles(root):                         # every databricks.yml under root
        for j in jobs(load_bundle(root, yml)):
            j.key, j.schedule, j.trigger, j.paused         # the base definition
            j.targets["prod"].schedule                     # a target's override, when it has one
            [(t.key, t.kind, t.file, t.run_job) for t in j.tasks]   # file: repo-relative, resolved

A bundle is its databricks.yml plus every file its `include:` globs name. A task's file is resolved
against the yml that declares it (`../pipelines/x.sql`, `${workspace.file_path}/pipelines/x`), and a
notebook path without an extension is matched to the file in the checkout (.py, .sql, .ipynb, .scala).
`run_job_task` names another job (`${resources.jobs.<key>.id}`): `Task.run_job` is that key. A target's
`resources.jobs.<key>` entries override the base job's schedule, trigger, pause state and parameters.
`${var.x}` is filled from the bundle's variable defaults, then the target's.

Needs PyYAML. Shared by the blackbox skill and other tools that read bundles.
"""

from __future__ import annotations

import glob
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

TRIGGERS = ("table_update", "file_arrival", "periodic")
TASK_KINDS = (
    ("notebook_task", "notebook_path"),
    ("sql_task", "file.path"),
    ("spark_python_task", "python_file"),
    ("python_wheel_task", "entry_point"),
    ("run_job_task", "job_id"),
    ("pipeline_task", "pipeline_id"),
    ("dbt_task", "project_directory"),
    ("condition_task", "op"),
    ("for_each_task", "inputs"),
)
EXTENSIONS = ("", ".py", ".sql", ".ipynb", ".scala", ".r")
VAR = re.compile(r"\$\{var\.([\w.-]+)\}")
JOB_REF = re.compile(r"\$\{resources\.jobs\.([\w-]+)\.id\}")


@dataclass
class Task:
    key: str
    kind: str  # notebook_task, sql_task, run_job_task, ...
    ref: str  # as written: the notebook path, SQL file, job reference, ...
    file: str = ""  # the repo-relative file it runs, when one resolves
    run_job: str = ""  # the job key a run_job_task starts
    depends_on: list[str] = field(default_factory=list)
    parameters: dict[str, str] = field(default_factory=dict)  # base_parameters / parameters
    warehouse: str = ""


@dataclass
class When:
    schedule: str = ""  # a quartz cron, or "every N <unit>"
    timezone: str = ""
    trigger: str = "manual"  # cron, table_update, file_arrival, periodic, continuous, manual
    trigger_detail: str = ""  # the tables or URL a trigger watches
    paused: bool | None = None


@dataclass
class Job:
    key: str
    name: str
    bundle: str  # the bundle's databricks.yml, repo-relative
    file: str  # the yml that declares the job, repo-relative
    when: When
    tasks: list[Task]
    parameters: dict[str, str]  # job-level parameters with their defaults
    timeout_s: int | None = None
    max_concurrent_runs: int | None = None
    notify_on_failure: list[str] = field(default_factory=list)
    description: str = ""
    targets: dict[str, When] = field(default_factory=dict)  # a target's override of `when`
    target_parameters: dict[str, dict[str, str]] = field(default_factory=dict)


def find_bundles(root: Path) -> list[Path]:
    """Every databricks.yml under root (not inside node_modules or hidden folders)."""
    return sorted(p for p in root.rglob("databricks.yml")
                  if not any(part.startswith(".") or part == "node_modules" for part in p.relative_to(root).parts))


def _read(path: Path) -> dict[str, Any]:
    try:
        return yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _merge(into: dict, more: dict) -> dict:
    for k, v in more.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v
    return into


def load_bundle(root: Path, yml: Path) -> dict[str, Any]:
    """A bundle's databricks.yml with its included files: {"root", "yml", "doc", "job_files", "variables"}."""
    doc = _read(yml)
    base = yml.parent
    job_files: dict[str, str] = {k: str(yml.relative_to(root)) for k in ((doc.get("resources") or {}).get("jobs") or {})}
    for pattern in doc.get("include") or []:
        for f in sorted(glob.glob(str(base / pattern), recursive=True)):
            part = _read(Path(f))
            for k in ((part.get("resources") or {}).get("jobs") or {}):
                job_files[k] = str(Path(f).relative_to(root))
            _merge(doc, {k: v for k, v in part.items() if k in ("resources", "variables", "targets")})
    variables = {k: str((v or {}).get("default", "")) if isinstance(v, dict) else str(v)
                 for k, v in (doc.get("variables") or {}).items()}
    return {"root": root, "yml": yml, "doc": doc, "job_files": job_files, "variables": variables}


def fill(value: Any, variables: dict[str, str]) -> str:
    """A value with ${var.x} filled from variables (unknown ones stay as written)."""
    return VAR.sub(lambda m: variables.get(m.group(1), m.group(0)), str(value)) if value is not None else ""


def _get(d: dict, dotted: str) -> Any:
    for part in dotted.split("."):
        d = d.get(part) if isinstance(d, dict) else None
    return d


def when_of(job: dict[str, Any], variables: dict[str, str]) -> When:
    w = When()
    if job.get("schedule"):
        s = job["schedule"]
        w.schedule, w.timezone, w.trigger = fill(s.get("quartz_cron_expression"), variables), s.get("timezone_id", ""), "cron"
        w.paused = str(fill(s.get("pause_status"), variables)).upper() == "PAUSED"
    elif job.get("trigger"):
        t = job["trigger"]
        for kind in TRIGGERS:
            if t.get(kind):
                w.trigger = kind
                spec = t[kind] or {}
                if kind == "periodic":
                    w.schedule = f"every {spec.get('interval')} {str(spec.get('unit', '')).lower()}"
                elif kind == "table_update":
                    w.trigger_detail = ", ".join(fill(x, variables) for x in spec.get("table_names") or [])
                elif kind == "file_arrival":
                    w.trigger_detail = fill(spec.get("url"), variables)
        w.paused = str(fill(t.get("pause_status"), variables)).upper() == "PAUSED"
    elif job.get("continuous"):
        w.trigger = "continuous"
        w.paused = str(fill((job["continuous"] or {}).get("pause_status"), variables)).upper() == "PAUSED"
    return w


def _override(base: When, job: dict[str, Any], variables: dict[str, str]) -> When:
    """A target's `when`: the base, with what the target's job entry sets."""
    w = When(**vars(base))
    if "schedule" in job:
        s = job["schedule"] or {}
        if s.get("quartz_cron_expression"):
            w.schedule, w.trigger = fill(s["quartz_cron_expression"], variables), "cron"
        if s.get("timezone_id"):
            w.timezone = s["timezone_id"]
        if "pause_status" in s:
            w.paused = str(fill(s["pause_status"], variables)).upper() == "PAUSED"
    if "trigger" in job:
        spec = job["trigger"] or {}
        t = when_of({"trigger": spec}, variables)
        if any(spec.get(k) for k in TRIGGERS):  # the target sets its own trigger; else only its pause state
            w.trigger, w.trigger_detail = t.trigger, t.trigger_detail or w.trigger_detail
            w.schedule = t.schedule or w.schedule
        if "pause_status" in spec:
            w.paused = t.paused
    return w


def resolve_file(root: Path, declared_in: str, ref: str, bundle_dir: Path) -> str:
    """The repo-relative file a task path names, or "" when none is in the checkout."""
    if not ref or "${resources." in ref:
        return ""
    ref = ref.replace("${workspace.file_path}", str(bundle_dir)).replace("${workspace.root_path}/files", str(bundle_dir))
    if "${" in ref:
        return ""
    base = Path(ref) if Path(ref).is_absolute() else (root / declared_in).parent / ref
    for ext in EXTENSIONS:
        cand = Path(str(base) + ext)
        try:
            rel = cand.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        if cand.is_file():
            return str(rel)
    return ""


def _params(items: Any, variables: dict[str, str]) -> dict[str, str]:
    if isinstance(items, dict):
        return {str(k): fill(v, variables) for k, v in items.items()}
    if isinstance(items, list):  # job parameters: [{name, default}] ; python tasks: [args]
        out = {}
        for i, p in enumerate(items):
            if isinstance(p, dict) and "name" in p:
                out[str(p["name"])] = fill(p.get("default"), variables)
            else:
                out[f"arg{i}"] = fill(p, variables)
        return out
    return {}


def jobs(bundle: dict[str, Any]) -> list[Job]:
    """Every job of a loaded bundle, with its tasks resolved and its targets' overrides."""
    root, doc, variables = bundle["root"], bundle["doc"], bundle["variables"]
    bundle_dir = bundle["yml"].parent
    out = []
    for key, job in sorted(((doc.get("resources") or {}).get("jobs") or {}).items()):
        job = job or {}
        declared = bundle["job_files"].get(key, str(bundle["yml"].relative_to(root)))
        tasks = []
        for t in job.get("tasks") or []:
            kind, ref = next(((k, _get(t[k], path)) for k, path in TASK_KINDS if t.get(k) is not None), ("", ""))
            spec = t.get(kind) or {}
            ref_s = fill(ref, variables) if not isinstance(ref, (dict, list)) else str(ref)[:200]
            run_job = (JOB_REF.search(str(ref or "")) or [None, ""])[1] if kind == "run_job_task" else ""
            tasks.append(Task(
                key=str(t.get("task_key")), kind=kind, ref=ref_s,
                file=resolve_file(root, declared, ref_s, bundle_dir) if kind in ("notebook_task", "sql_task", "spark_python_task") else "",
                run_job=run_job,
                depends_on=[str(d.get("task_key")) for d in t.get("depends_on") or [] if isinstance(d, dict)],
                parameters=_params(spec.get("base_parameters") or spec.get("parameters") or spec.get("job_parameters"), variables),
                warehouse=fill(spec.get("warehouse_id"), variables),
            ))
        base = when_of(job, variables)
        j = Job(
            key=key, name=fill(job.get("name"), variables), bundle=str(bundle["yml"].relative_to(root)), file=declared,
            when=base, tasks=tasks, parameters=_params(job.get("parameters"), variables),
            timeout_s=job.get("timeout_seconds"), max_concurrent_runs=job.get("max_concurrent_runs"),
            notify_on_failure=list(((job.get("email_notifications") or {}).get("on_failure")) or []),
            description=" ".join(str(job.get("description") or "").split()),
        )
        for target, tdoc in (doc.get("targets") or {}).items():
            tvars = {**variables, **{k: str(v) for k, v in ((tdoc or {}).get("variables") or {}).items()
                                    if not isinstance(v, dict)}}
            tjob = (((tdoc or {}).get("resources") or {}).get("jobs") or {}).get(key)
            j.targets[target] = _override(when_of(job, tvars), tjob, tvars) if tjob is not None else when_of(job, tvars)
            if tjob and tjob.get("parameters"):
                j.target_parameters[target] = _params(tjob["parameters"], tvars)
        out.append(j)
    return out
