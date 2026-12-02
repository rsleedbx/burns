#!/usr/bin/env python3
"""meaning: functions near a new one by what they do, from code embeddings (a Databricks serving endpoint).

The token and effect rules (reuse_index.similar) find copies written alike; this finds the same job written
differently (another repo's checksum done with xxhash64, a second fallback for one query). Each function's vector
comes from its code (path, name, body; the body alone beat the docstring, tried 2026-11-29). Vectors are cached by
the text's hash in ~/.cache/reuse-first/meaning.sqlite, so a function is embedded once until it changes.

The call is `databricks api post /serving-endpoints/<endpoint>/invocations --profile <p>`: the CLI signs in, so no
token is read here. repos.json "meaning": {"enabled", "endpoint" (default databricks-gte-large-en), "profiles"
(default the judge's; none set: meaning search is off)}; a profile that fails is skipped for 10 minutes. Similarities from this model are compressed
(half of all pairs score above 0.70), so neighbours are ranked, not cut at a threshold: the k nearest are candidates
for the judge (nodup), which decides.

    meaning.py fill <repo root>             # embed every function of the repo not cached yet (once; then on change)
    meaning.py near <file> <function> [-k 8]  # the k nearest functions of its repo, by meaning
"""
from __future__ import annotations

import array
import functools
import hashlib
import json
import math
import operator
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reuse_index as ri  # noqa: E402

DB = ri.CACHE / "meaning.sqlite"
DOWN = ri.CACHE / "meaning-down.json"
DOWN_SECONDS = 600
BATCH = 32
MAX_CHARS = 1800
CALL_TIMEOUT = 60
COVERED = 0.9   # a repo is searched once this share of its functions has vectors (else: filled in the background)


def config() -> dict[str, Any]:
    m = ri.load_config().get("meaning") or {}
    j = ri.load_config().get("judge") or {}
    profiles = list(m.get("profiles") or j.get("profiles") or [])
    return {"enabled": m.get("enabled", True) and bool(profiles), "endpoint": m.get("endpoint", "databricks-gte-large-en"),
            "profiles": profiles}


@functools.lru_cache(maxsize=4096)
def _lines(path: str) -> tuple[str, ...] | None:
    try:
        return tuple(Path(path).read_text(errors="replace").splitlines())
    except OSError:
        return None


def text_of(row: ri.Row) -> str | None:
    """The function's text as embedded: its path and name, then its code (None when the file is gone)."""
    lines = _lines(str(Path(row["root"]) / row["path"]))
    if lines is None:
        return None
    start = max(int(row.get("line") or 1) - 1, 0)
    body = "\n".join(lines[start:start + int(row.get("lines") or 1)])
    return f"{row['path']}::{row['name']}\n{body[:MAX_CHARS]}"


def _key(text: str) -> str:
    return hashlib.sha256(f"{config()['endpoint']}\x00{text}".encode()).hexdigest()[:32]


def _db() -> sqlite3.Connection:
    ri.CACHE.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS vec (k TEXT PRIMARY KEY, v BLOB)")
    return c


def cached(keys: list[str]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    with _db() as c:
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            for k, v in c.execute(f"SELECT k, v FROM vec WHERE k IN ({','.join('?' * len(part))})", part):
                a = array.array("f")
                a.frombytes(v)
                out[k] = a.tolist()
    return out


def _down() -> dict[str, float]:
    try:
        return {p: t for p, t in json.loads(DOWN.read_text()).items() if time.time() - t < DOWN_SECONDS}
    except (OSError, ValueError):
        return {}


def call(texts: list[str]) -> list[list[float]] | None:
    """One endpoint call for up to BATCH texts, on the first profile that answers (None: none did)."""
    cfg, down = config(), _down()
    body = json.dumps({"input": texts})
    for p in cfg["profiles"]:
        if p in down:
            continue
        try:
            r = subprocess.run(["databricks", "api", "post", f"/serving-endpoints/{cfg['endpoint']}/invocations",
                                "--profile", p, "--json", body], capture_output=True, text=True,
                               timeout=CALL_TIMEOUT, check=False)
            data = json.loads(r.stdout)["data"] if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            data = None
        if data:
            return [d["embedding"] for d in sorted(data, key=lambda d: d["index"])]
        down[p] = time.time()
        DOWN.write_text(json.dumps(down))
    return None


def vectors(texts: list[str], embed_missing: bool = True) -> list[list[float] | None]:
    """Each text's vector: cached, else embedded now (embed_missing) and cached; None where it couldn't be."""
    keys = [_key(t) for t in texts]
    have = cached(keys)
    missing = [i for i, k in enumerate(keys) if k not in have]
    if embed_missing and missing and config()["enabled"]:
        with _db() as c:
            for i in range(0, len(missing), BATCH):
                part = missing[i:i + BATCH]
                got = call([texts[j] for j in part])
                if got is None:
                    break
                for j, v in zip(part, got):
                    v = _unit(v)   # stored unit length: a similarity is then a dot product
                    have[keys[j]] = v
                    c.execute("INSERT OR REPLACE INTO vec VALUES (?, ?)", (keys[j], array.array("f", v).tobytes()))
    return [have.get(k) for k in keys]


def repo_rows(root: Path, data: dict[str, Any] | None = None) -> list[ri.Row]:
    """The repo's function rows (this clone only), tests left out."""
    data = data or ri.load() or {"repos": {}}
    return [r for r in ri.all_rows(data) if r["root"] == str(root) and not ri.is_test(r["path"])]


def fill(root: Path) -> tuple[int, int]:
    """Vectors for every function of the repo: (embedded or cached, of all)."""
    rows = repo_rows(root)
    texts = [t for t in (text_of(r) for r in rows) if t]
    got = vectors(texts)
    return sum(v is not None for v in got), len(texts)


def _fill_later(root: Path) -> None:
    """The repo's vectors filled in the background (the hook doesn't wait for them)."""
    try:
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "fill", str(root)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def near(name: str, body: str, path: str, root: Path, rows: list[ri.Row] | None = None, k: int = 10,
         exclude: set | None = None, wait: bool = False) -> list[tuple[float, ri.Row]]:
    """The k functions of root's repo nearest the given one by meaning, outside its own file: [(similarity, row)].
    [] while the repo's vectors aren't filled (wait=False starts filling them in the background), the endpoint is
    unreachable, or meaning is off. body: the function's source as the file has it (its docstring too), as the
    stored rows are embedded."""
    if not config()["enabled"]:
        return []
    rows = [r for r in (rows if rows is not None else repo_rows(root))
            if r["root"] == str(root) and r["path"] != path and not ri.is_test(r["path"])
            and (r["root"], r["path"], r["name"]) not in (exclude or set())]
    texts = [text_of(r) for r in rows]
    pick = [(r, t) for r, t in zip(rows, texts) if t]
    if not pick:
        return []
    vecs = vectors([t for _, t in pick], embed_missing=wait)
    if sum(v is not None for v in vecs) < COVERED * len(pick):
        if not wait:
            _fill_later(root)
        return []
    q = vectors([f"{path}::{name}\n{body[:MAX_CHARS]}"])[0]
    if q is None:
        return []
    scored = [(sum(map(operator.mul, q, v)), r) for (r, _), v in zip(pick, vecs) if v is not None]
    scored.sort(key=lambda x: -x[0])
    return scored[:k]


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "fill":
        n, of = fill(Path(argv[1]).resolve())
        print(f"{n} of {of} functions have vectors")
        return 0 if n == of else 1
    if len(argv) >= 3 and argv[0] == "near":
        f = Path(argv[1]).resolve()
        root = ri.repo_root(f)
        k = int(argv[argv.index("-k") + 1]) if "-k" in argv else 8
        if root is None:
            print(f"{f}: not in a git checkout")
            return 2
        rel = str(f.relative_to(root))
        fn = next((x for x in ri.added_functions("", f.read_text(errors="replace"), rel) if x["name"] == argv[2]), None)
        if fn is None:
            print(f"no function {argv[2]} in {rel}")
            return 2
        for s, r in near(fn["name"], fn["body"], rel, root, k=k, wait=True):
            print(f"{s:.3f}  {r['path']}:{r['line']}  {r['name']}" + (f"  ({r['doc'][:80]})" if r.get("doc") else ""))
        return 0
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
