"""toolbox: a repo's one default tool per job, and the files that do the job a second way.

A repo states its defaults in toolbox.yaml or toolbox.json, at its root or in .claude/ (repos.json "toolbox":
{"<repo>": "<path in the repo>"} names another place):

    repos: [other-repo]                     # optional: these repos (names from repos.json) follow it too
    jobs:
    - job: command-line arguments (Python)
      default: argparse
      match: ['^import argparse']           # regexes over code files: a file that matches uses the default
      also: {typer: ['^import typer']}      # second ways: name -> regexes

`reuse.py toolbox` counts the files on each side; `reuse.py find` names the default for a job you search for;
`nodup.py review` lists the second ways. A .yaml file needs PyYAML; a .json one needs nothing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import reuse_index as ri

PLACES = ("toolbox.yaml", "toolbox.yml", "toolbox.json", ".claude/toolbox.yaml", ".claude/toolbox.yml",
          ".claude/toolbox.json")
WORD = re.compile(r"[a-z0-9]+")


class ToolboxError(Exception):
    """A toolbox file that can't be read (bad YAML/JSON, or a .yaml file without PyYAML)."""


def path_of(repo: str, root: Path) -> Path | None:
    """The repo's toolbox file: the repos.json "toolbox" entry, else the first of PLACES that exists."""
    named = (ri.load_config().get("toolbox") or {}).get(repo)
    for rel in [named] if named else PLACES:
        if (root / rel).is_file():
            return root / rel
    return None


def load(path: Path) -> dict[str, Any]:
    if path.suffix == ".json":
        parse = json.loads
    else:
        try:
            import yaml
        except ImportError:
            raise ToolboxError(f"{path}: a YAML toolbox needs PyYAML (pip install pyyaml), or use toolbox.json") from None
        parse = yaml.safe_load
    try:
        data = parse(path.read_text())
    except Exception as e:   # json's ValueError, yaml's YAMLError
        raise ToolboxError(f"{path}: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise ToolboxError(f"{path}: expected a mapping with a jobs list")
    for i, j in enumerate(data["jobs"], 1):   # one bad entry is this file's error, not a crash in find
        ok = isinstance(j, dict) and isinstance(j.get("job"), str) and isinstance(j.get("default"), str) \
            and isinstance(j.get("match") or [], list) and isinstance(j.get("also") or {}, dict) \
            and all(isinstance(v, list) for v in (j.get("also") or {}).values())
        if not ok:
            raise ToolboxError(f"{path}: job {i} needs job and default (text), match (a list), also (name: list)")
    if not isinstance(data.get("repos") or [], list):
        raise ToolboxError(f"{path}: repos must be a list of repo names")
    return data


def toolboxes(repos: list[str] | None = None, here: Path | None = None) -> list[dict[str, Any]]:
    """Each repo's toolbox: {repo, root, path, repos (the repos it covers, itself first), roots (their checkouts),
    jobs, error}. repos: only the toolboxes that cover one of these. here: the checkout you're in, read even when
    repos.json doesn't list it (a worktree). A file that can't be read comes back with its error and no jobs."""
    targets = ri.repo_targets()
    if here is not None and here not in targets.values():
        targets[ri.repo_name(here)] = here
    out = []
    for name, root in targets.items():
        f = path_of(name, root) if root.is_dir() else None
        if f is None:
            continue
        try:
            data, error = load(f), ""
        except ToolboxError as e:
            data, error = {"jobs": []}, str(e)
        covers = [name] + [r for r in data.get("repos") or [] if r != name]
        if repos and not set(covers) & set(repos):
            continue
        out.append({"repo": name, "root": root, "path": f, "repos": covers, "jobs": data["jobs"], "error": error,
                    "roots": {r: targets[r] for r in covers if r in targets and targets[r].is_dir()}})
    return out


def code_texts(roots: dict[str, Path]) -> dict[str, str]:
    """'<repo>:<path>' -> text for every non-test code file of these checkouts."""
    out = {}
    for name, root in roots.items():
        for p in ri.repo_files(root):
            rel = str(p.relative_to(root))
            if ri.is_code(p) and not ri.is_test(rel):
                try:
                    out[f"{name}:{rel}"] = p.read_text(errors="replace")
                except OSError:
                    continue
    return out


def counts(box: dict[str, Any], texts: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Per job: {job, default, default_files (how many), also {second way: [files]}} over the repos it covers."""
    texts = code_texts(box["roots"]) if texts is None else texts

    def matching(pats: list[str]) -> list[str]:
        rx = [re.compile(x, re.MULTILINE) for x in pats]
        return sorted(k for k, t in texts.items() if any(r.search(t) for r in rx))

    return [{"job": j["job"], "default": j["default"], "default_files": len(matching(j.get("match") or [])),
             "also": {name: matching(pats) for name, pats in (j.get("also") or {}).items()}} for j in box["jobs"]]


def words(s: str) -> set[str]:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s).lower().replace("_", " ").replace("-", " ")
    return set(WORD.findall(s))


def defaults_for(query: list[str], repos: list[str] | None = None, here: Path | None = None) -> list[tuple[str, str, str]]:
    """(repo, job, default) for the jobs whose name or default shares a word with the query."""
    q = set().union(*(words(w) for w in query)) if query else set()
    return [(b["repo"], j["job"], j["default"]) for b in toolboxes(repos, here) for j in b["jobs"]
            if q & (words(j["job"]) | words(j["default"]))]


def table(box: dict[str, Any]) -> str:
    """The markdown table `reuse.py toolbox` prints for one toolbox."""
    gone = [r for r in box["repos"] if r not in box["roots"]]
    lines = [f"## {box['repo']} ({box['path']}; covers {', '.join(box['repos'])})", ""] + \
        ([f"- not checked out here, not counted: {', '.join(gone)}", ""] if gone else [])
    if box["error"]:
        return "\n".join(lines + [f"- {box['error']}", ""])
    lines += ["| Job | Default (files) | Second ways (files) |", "|---|---|---|"]
    for r in counts(box):
        also = ", ".join(f"{k} {len(v)}" for k, v in r["also"].items()) or "-"
        lines.append(f"| {r['job']} | {r['default']} ({r['default_files']}) | {also} |")
    return "\n".join(lines + [""])
