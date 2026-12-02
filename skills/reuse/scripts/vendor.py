"""Shared units: one master, and controlled copies in repos that must stay self-contained.

A unit is a few files kept once in the master folder (MASTER: REUSE_FIRST_SHARED, else
~/.claude/reuse-first/shared): <unit>/<files>, listed in registry.json. A repo that needs a unit gets a
copy, recorded in the repo's .vendored.json with the master's content hash. Each copied file gets a
first comment line saying it's a vendored copy; the hash leaves that line out, so a copy and its
master compare equal.

States, per copied file (`vendor status`):
  current   the copy equals the master
  stale     the master changed since the copy; `vendor sync` updates it
  drift     the copy was edited in the repo; fold the change into the master (`vendor promote`),
            or `vendor sync --force` to drop it
  missing   the recorded file isn't there
The header and the hook never name a repo or a path, so copies can live in public repos.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

SKILL = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("REUSE_FIRST_HOME", Path.home() / ".claude/reuse-first")).expanduser()
MASTER = Path(os.environ.get("REUSE_FIRST_SHARED", HOME / "shared")).expanduser()
REGISTRY = MASTER / "registry.json"
MARK = "Vendored copy of shared unit"


def comment(path: str) -> str:
    return "//" if Path(path).suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") else "#"


def header(unit: str, path: str) -> str:
    text = f"{MARK} '{unit}': edit the master, then run `reuse.py vendor sync` (any other edit shows as drift)."
    if Path(path).suffix == ".md":
        return f"<!-- {text} -->\n"
    return f"{comment(path)} {text}\n"


def strip_header(text: str) -> str:
    """The text without the vendored-copy line (wherever the shebang put it)."""
    return "".join(line for line in text.splitlines(keepends=True) if MARK not in line)


def with_header(text: str, unit: str, path: str) -> str:
    body = strip_header(text)
    lines = body.splitlines(keepends=True)
    if lines and lines[0].startswith("#!"):
        return lines[0] + header(unit, path) + "".join(lines[1:])
    if Path(path).suffix == ".md" and lines and lines[0].strip() == "---":
        # After the front matter, so a copied SKILL.md still loads as a skill.
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            return "".join(lines[:end + 1]) + header(unit, path) + "".join(lines[end + 1:])
    return header(unit, path) + body


def digest(text: str) -> str:
    return hashlib.sha256(strip_header(text).encode()).hexdigest()[:16]


def registry() -> dict[str, Any]:
    return json.loads(REGISTRY.read_text()) if REGISTRY.exists() else {"units": {}}


def save_registry(reg: dict[str, Any]) -> None:
    MASTER.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(json.dumps(reg, indent=1, sort_keys=True) + "\n")


def register(unit: str, files: list[Path], description: str, base: Path | None = None) -> list[str]:
    """Make (or update) a unit's master from files; returns the master files. With base, a file
    keeps its path under base (scripts/x.py), so a unit can be a whole skill folder."""
    reg = registry()
    folder = MASTER / unit
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for f in files:
        name = str(f.resolve().relative_to(base.resolve())) if base else f.name
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(strip_header(f.read_text()))
        names.append(name)
    entry = reg["units"].setdefault(unit, {"files": [], "description": description})
    entry["files"] = sorted(set(entry["files"]) | set(names))
    if description:
        entry["description"] = description
    save_registry(reg)
    return [str(folder / n) for n in names]


def manifest(root: Path) -> dict[str, Any]:
    f = root / ".vendored.json"
    return json.loads(f.read_text()) if f.exists() else {"copies": []}


def save_manifest(root: Path, m: dict[str, Any]) -> None:
    m["copies"].sort(key=lambda c: (c["unit"], c["dest"]))
    (root / ".vendored.json").write_text(json.dumps(m, indent=1) + "\n")


def master_path(copy: dict[str, Any]) -> Path:
    return MASTER / copy["unit"] / copy["file"]


def copy_record(root: Path | None, rel: str) -> dict[str, Any] | None:
    if root is None:
        return None
    return next((c for c in manifest(root)["copies"] if c["dest"] == rel), None)


def add(root: Path, unit: str, dest_dir: str) -> list[str]:
    """Copy every file of unit into root/dest_dir and record the copies."""
    reg = registry()
    if unit not in reg["units"]:
        raise SystemExit(f"no shared unit {unit!r}; units: {', '.join(sorted(reg['units'])) or 'none'}")
    m = manifest(root)
    done = []
    dest = Path(dest_dir).expanduser()
    if dest.is_absolute():  # record the copy under the repo, as `vendor add --dest <relative>` does
        try:
            dest = dest.resolve().relative_to(root.resolve())
        except ValueError:
            raise SystemExit(f"{dest_dir} isn't inside {root}") from None
    for name in reg["units"][unit]["files"]:
        src = MASTER / unit / name
        rel = str(dest / name)
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(with_header(src.read_text(), unit, rel))
        m["copies"] = [c for c in m["copies"] if c["dest"] != rel]
        m["copies"].append({"unit": unit, "file": name, "dest": rel, "hash": digest(src.read_text())})
        done.append(rel)
    save_manifest(root, m)
    return done


def state(root: Path, c: dict[str, Any]) -> str:
    dest, src = root / c["dest"], master_path(c)
    if not dest.exists():
        return "missing"
    copy_h = digest(dest.read_text())
    master_h = digest(src.read_text()) if src.exists() else None
    if copy_h != c["hash"]:
        return "drift"
    if master_h != c["hash"]:
        return "stale"
    return "current"


def status(root: Path) -> list[dict[str, Any]]:
    return [{**c, "state": state(root, c)} for c in manifest(root)["copies"]]


def sync(root: Path, unit: str | None = None, force: bool = False) -> list[dict[str, Any]]:
    """Update stale copies from the master; drifted ones only with force."""
    m = manifest(root)
    out = []
    for c in m["copies"]:
        if unit and c["unit"] != unit:
            continue
        st = state(root, c)
        if st in ("stale", "missing") or (st == "drift" and force):
            src = master_path(c)
            (root / c["dest"]).parent.mkdir(parents=True, exist_ok=True)
            (root / c["dest"]).write_text(with_header(src.read_text(), c["unit"], c["dest"]))
            c["hash"] = digest(src.read_text())
            out.append({**c, "state": f"{st} -> current"})
        else:
            out.append({**c, "state": st})
    save_manifest(root, m)
    return out


def promote(root: Path, dest: str) -> dict[str, Any]:
    """Make a drifted copy's change the master's, then record the copy as current."""
    m = manifest(root)
    c = next((c for c in m["copies"] if c["dest"] == dest), None)
    if c is None:
        raise SystemExit(f"{dest} isn't a recorded copy in {root}")
    text = strip_header((root / dest).read_text())
    master_path(c).write_text(text)
    c["hash"] = digest(text)
    save_manifest(root, m)
    return c
