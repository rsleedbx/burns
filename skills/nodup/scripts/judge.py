"""Judge by meaning: ask ai_decide (Databricks AI Functions REST API) whether two functions do the same job.

The local rule (reuse_index.pair_score) finds candidates by tokens and effects. The judge then:
- drops a flagged pair it calls "overlap" or "different" (fewer false alarms), and
- promotes a near miss it calls "duplicate" (fewer misses: one job, different words and calls).

One question (choice): duplicate / overlap / different, on "Code A (new) ... Code B (existing) ...".
Checked on 9 labelled pairs (duplicates a tools repo removed, look-alikes, and two status-badge
functions over different statuses): every top choice was right. Send one question per call: a second
question in the same call changes the answers.

The call goes through `databricks api post /api/2.0/ai-functions/ai-decide --profile <p>`: the CLI
signs in, so no token is read or passed here. Profiles come from repos.json "judge.profiles"
(no default: with none set the judge is off and the local rule decides); a profile that fails is skipped for 10
minutes. repos.json "judge.path" overrides the API path. Verdicts are
cached by the two bodies' hash. Any failure returns None: the caller keeps the local rule's answer.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import reuse_index as ri

PATH = "/api/2.0/ai-functions/ai-decide"
CACHE_FILE = ri.CACHE / "judge.json"
DOWN_FILE = ri.CACHE / "judge-down.json"
DOWN_SECONDS = 600
CALL_TIMEOUT = 8
MAX_CHARS = 4000
LOCK = threading.Lock()
KEEP_MIN = 0.5      # a flagged pair is kept when "duplicate" reaches this (or is the top choice)
PROMOTE_MIN = 0.7   # a near miss is promoted when "duplicate" reaches this
QUESTIONS = {
    "relation": {
        "type": "choice",
        "instructions": "Compare code A (new) with code B (existing). Which describes them?",
        "criteria": {
            "duplicate": "Same operation on the same data and the same result; one can replace the other, "
                         "maybe with an added parameter.",
            "overlap": "B does A's job as one step among several, or A is a part of B.",
            "different": "Different operations, such as read versus write, or unrelated jobs; or the same shape "
                         "over different data (different cases, keys, statuses or values).",
        },
    }
}


SKILL_QUESTIONS = {
    "relation": {
        "type": "choice",
        "instructions": "Compare skill A (new) with skill B (existing), from their names and descriptions. "
                        "Which describes them?",
        "criteria": {
            "duplicate": "The same job: a user would reach for either one for the same tasks, so A shouldn't "
                         "exist beside B.",
            "overlap": "Part of the same job: A should extend B, or one should use the other, rather than "
                       "repeat its steps.",
            "different": "Different jobs, even if they share tools, products or words.",
        },
    }
}
SETTING_QUESTIONS = {
    "relation": {
        "type": "choice",
        "instructions": "A is a setting someone recorded about a system (its id, what it means, its value, where "
                        "it applies). B is a named number in that system's code, with the lines around it. Is B the "
                        "setting A describes?",
        "criteria": {
            "duplicate": "Yes: B sets what A describes (same quantity and purpose), whatever B is called.",
            "overlap": "Related: B bounds the same thing in another place, or A's value is derived from B.",
            "different": "No: B bounds something else and only the number is the same.",
        },
    }
}
LABELS = {"code": ("Code A (new)", "Code B (existing)"), "skill": ("Skill A (new)", "Skill B (existing)"),
          "setting": ("A (recorded setting)", "B (named number in the code)")}


def config() -> dict[str, Any]:
    j = ri.load_config().get("judge") or {}
    profiles = list(j.get("profiles") or [])
    return {"enabled": j.get("enabled", True) and bool(profiles), "profiles": profiles, "path": j.get("path") or PATH}


def _read(f: Path) -> dict[str, Any]:
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def _write(f: Path, data: dict[str, Any]) -> None:
    ri.CACHE.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f".{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(f)


def questions_for(kind: str) -> dict[str, Any]:
    return {"skill": SKILL_QUESTIONS, "setting": SETTING_QUESTIONS}.get(kind, QUESTIONS)


def key(a: str, b: str, kind: str = "code") -> str:
    q = json.dumps(questions_for(kind), sort_keys=True)
    return hashlib.sha256(f"{a}\x00{b}\x00{q}".encode()).hexdigest()[:24]


def call(a: str, b: str, profile: str, kind: str = "code", path: str = PATH) -> dict[str, Any] | None:
    """One ai_decide call: {"choice", "duplicate", "overlap"} or None on any failure."""
    la, lb = LABELS[kind]
    state = f"{la}:\n{a[:MAX_CHARS]}\n\n{lb}:\n{b[:MAX_CHARS]}"
    body = json.dumps({"state": state, "questions": questions_for(kind), "options": {"version": "1.0"}})
    try:
        res = subprocess.run(["databricks", "api", "post", path, "--profile", profile, "--json", body],
                             capture_output=True, text=True, timeout=CALL_TIMEOUT)
        ans = json.loads(res.stdout)["response"]["answers"]["relation"] if res.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError):
        return None
    if not ans:
        return None
    probs = ans.get("probabilities") or {}
    return {"choice": ans.get("choice"), "duplicate": float(probs.get("duplicate", 0.0)),
            "overlap": float(probs.get("overlap", 0.0))}


def judge(a: str, b: str, kind: str = "code") -> dict[str, Any] | None:
    """The verdict for (new a, existing b), from the cache or the first profile that answers.
    kind: "code" (function bodies), "skill" (a skill's name and description), or "setting" (a recorded
    setting against a named number in code, with its context)."""
    k = key(a, b, kind)
    hit = _read(CACHE_FILE).get(k)
    if hit:
        return hit
    cfg = config()
    if not cfg["enabled"]:
        return None
    down = _read(DOWN_FILE)
    for p in cfg["profiles"]:
        if time.time() - down.get(p, 0) < DOWN_SECONDS:
            continue
        got = call(a, b, p, kind, cfg["path"])
        if got:
            got["profile"] = p
            with LOCK:
                cache = _read(CACHE_FILE)
                cache[k] = got
                _write(CACHE_FILE, cache)
            return got
        with LOCK:
            down = _read(DOWN_FILE) | {p: time.time()}
            _write(DOWN_FILE, down)
    return None


def judge_many(pairs: list[tuple[str, str]], workers: int = 6, kind: str = "code") -> list[dict[str, Any] | None]:
    if not pairs:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(pairs))) as ex:
        return list(ex.map(lambda p: judge(p[0], p[1], kind), pairs))


SKILL_ASK_MIN = 0.6  # a skill pair is asked about when duplicate + overlap reach this


def skill_text(r: dict[str, Any]) -> str:
    return f"{r['name']}: {r['doc']}"


def skill_asks(v: dict[str, Any] | None) -> bool:
    return bool(v) and v["choice"] != "different" and v["duplicate"] + v.get("overlap", 0.0) >= SKILL_ASK_MIN  # type: ignore[index]


def body_of(r: ri.Row) -> str:
    """An indexed function's body, read again from its file (the index keeps tokens, not text)."""
    try:
        text = (Path(r["root"]) / r["path"]).read_text(errors="replace")
    except OSError:
        return ""
    fns = [f for f in ri.functions(text, r["path"]) if f["name"] == r["name"]]
    if not fns:
        return ""
    return min(fns, key=lambda f: abs(f["line"] - r["line"]))["body"]


def keeps(v: dict[str, Any] | None) -> bool:
    """A flagged pair stays flagged unless the judge answered and didn't call it a duplicate."""
    return v is None or v["choice"] == "duplicate" or v["duplicate"] >= KEEP_MIN


def promotes(v: dict[str, Any] | None) -> bool:
    return bool(v) and v["choice"] == "duplicate" and v["duplicate"] >= PROMOTE_MIN  # type: ignore[index]
