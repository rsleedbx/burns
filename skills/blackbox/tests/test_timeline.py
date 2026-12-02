"""Offline tests for timeline: facts, diffs, selectors, daily picks, the bisect and time order."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import timeline  # noqa: E402


def map_db(tmp: Path, max_fetches: str, paused: int) -> Path:
    db = tmp / "map.db"
    c = sqlite3.connect(db)
    c.executescript(
        "CREATE TABLE rest (kind, family, method, target, function);"
        "CREATE TABLE jobs (job, trigger, schedule, paused); CREATE TABLE job_targets (job, target, trigger, schedule, paused);"
        'CREATE TABLE limits (name, value, file); CREATE TABLE controls (kind, name, "default", documented);'
        "CREATE TABLE table_uses (op, key, file);")
    c.execute("INSERT INTO rest VALUES ('call', 'gmail', 'messages.get', 'messages', 'Fetcher::fetch')")
    c.execute("INSERT INTO jobs VALUES ('fetch', 'cron', '0 0 16 * * ?', ?)", (paused,))
    c.execute("INSERT INTO limits VALUES ('max_fetches', ?, 'job.py')", (max_fetches,))
    c.execute("INSERT INTO table_uses VALUES ('write', 'bronze.raw_gmail_messages', 'job.py')")
    c.commit()
    return db


def test_facts_and_diff(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    old = timeline.facts(map_db(tmp_path / "a", "30000", 1))
    new = timeline.facts(map_db(tmp_path / "b", "60000", 0))
    assert old["limit:max_fetches"] == "30000 (job.py)" and old["job:fetch"] == "base cron 0 0 16 * * ? paused"
    assert old["rest:gmail:messages.get messages"] == "Fetcher::fetch"
    changed = {sel: (o, n) for kind, sel, o, n in timeline.diff(old, new) if kind == "changed"}
    assert set(changed) == {"limit:max_fetches", "job:fetch"}
    assert timeline.select(new, "max_fetches") == ["limit:max_fetches"]
    assert timeline.select(new, "job:fetch") == ["job:fetch"]


def test_daily_bisect_and_time_order() -> None:
    cs = [("a", "2026-11-19T09:00:00-05:00", "x", "s"), ("b", "2026-11-19T18:00:00-05:00", "x", "s"),
          ("c", "2026-11-20T10:00:00-05:00", "x", "s")]
    assert [c[0] for c in timeline.daily(cs)] == ["b", "c"]
    values = {"c0": "old", "c1": "old", "c2": "old", "c3": "new", "c4": "new"}
    assert timeline.bisect(list(values), values.__getitem__, "old") == 3
    assert timeline.utc("2026-11-20T10:33:53-05:00") > timeline.utc("2026-11-20T07:00:00-08:00")
