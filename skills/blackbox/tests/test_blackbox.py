"""Offline tests for blackbox.py: the parsers, version labels, and the caller walk on a tiny graph."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import blackbox as bb  # noqa: E402


def test_google_method_takes_the_call_right_before_execute() -> None:
    cases = {
        'self._called(lambda: self._messages.list(userId="me", q=x).execute())': ("gmail", "messages.list"),
        'self._messages.get(userId="me", id=h, format="metadata").execute()': ("gmail", "messages.get"),
        'users.getProfile(userId="me").execute()': ("gmail", "users.getProfile"),
        'service.users().messages().list(userId="me").execute()': ("gmail", "users.messages.list"),
        "svc.files().list(q=q).execute()": ("drive", "files.list"),
        "svc.events().list(calendarId=c).execute()": ("calendar", "events.list"),
    }
    for text, want in cases.items():
        assert bb.google_method(text) == want, text
    # labels: Gmail or Drive by the file
    assert bb.google_method("self._svc.labels().get(name=n).execute()", "libs/x/drive.py") == ("drive", "labels.get")
    assert bb.google_method("svc.users().labels().list().execute()", "gws/gmail_x.py") == ("gmail", "users.labels.list")


def test_http_method_reads_verb_and_target() -> None:
    assert bb.http_method("http", 'requests.post("https://slack.com/api/chat.postMessage", json=b)') == (
        "slack",
        "POST",
        '"https://slack.com/api/chat.postMessage"',
    )
    assert bb.http_method("databricks", 'w.api_client.do("GET", "/api/2.0/jobs/list", query=q)')[:2] == (
        "databricks",
        "GET",
    )
    assert bb.http_method("http", 'client.request("PATCH", url, json=x)')[1] == "PATCH"
    assert bb.http_method("http", "fetch(`/api/usecases/${id}`)")[1:] == ("FETCH", "`/api/usecases/${id}`")


def test_version_of_takes_the_first_matching_entry() -> None:
    versions = [
        {"id": "app.v2", "globs": ["app-memory/**", "libs/app_contracts/**"]},
        {"id": "app.v1", "globs": ["legacy/**", "crawler/**"]},
        {"id": "shared", "globs": ["libs/**"]},
    ]
    assert bb.version_of("app-memory/control-plane/a.py", versions) == "app.v2"
    assert bb.version_of("libs/app_contracts/x.py", versions) == "app.v2"
    assert bb.version_of("libs/app_clients/dwd.py", versions) == "shared"
    assert bb.version_of("crawler/app_crawler/gws_dwd/gmail_fetch.py", versions) == "app.v1"
    assert bb.version_of("docs/x.md", versions) == ""


def test_wrapper_helpers_read_params_and_arguments() -> None:
    assert bb.param_names(
        "(\n    method: str,\n    path: str,\n    params: dict[str, str] | None = None,\n) -> dict"
    ) == ["method", "path", "params"]
    assert bb.param_names("(self, *, url, timeout=30)") == ["url", "timeout"]
    assert bb.split_args('"GET", f"{a}/b(c, d)", params={"x": 1, "y": 2})') == [
        '"GET"',
        'f"{a}/b(c, d)"',
        'params={"x": 1, "y": 2}',
    ]
    assert (
        bb.PATH_PARAM.fullmatch("base_url") and bb.PATH_PARAM.fullmatch("path") and not bb.PATH_PARAM.fullmatch("resp")
    )


def callers_index(tmp: Path) -> Path:
    """sql (lib/q.py:5) called by a function (load, itself called at module level), by module-level code
    (the file node, twice) and by a module-level assignment (src = sql(...))."""
    db = tmp / "codegraph.db"
    g = sqlite3.connect(db)
    g.executescript(
        "CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, start_line INT,"
        " end_line INT, signature TEXT);"
        "CREATE TABLE edges (source TEXT, target TEXT, kind TEXT, line INT);")
    g.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        ("sql", "function", "sql", "sql", "lib/q.py", 5, 9, "(q)"),
        ("load", "function", "load", "load", "lib/q.py", 12, 20, "()"),
        ("fq", "file", "q.py", "lib/q.py", "lib/q.py", 1, 90, None),
        ("src", "variable", "src", "src", "lib/q.py", 40, 40, None),
        ("fr", "file", "run.py", "run.py", "run.py", 1, 30, None),
        ("lonely", "function", "lonely", "lonely", "lib/q.py", 80, 85, "()"),
    ])
    g.executemany("INSERT INTO edges VALUES (?, ?, ?, ?)", [
        ("load", "sql", "calls", 15), ("load", "sql", "calls", 18), ("fq", "sql", "calls", 60),
        ("fq", "sql", "calls", 55), ("src", "sql", "calls", 40), ("fr", "load", "calls", 7)])
    g.commit()
    g.close()
    return db


def test_callers_name_module_level_code_and_give_each_call_line(tmp_path: Path) -> None:
    g = bb.Graph(callers_index(tmp_path))
    (m,) = g.named("sql")
    got = bb.callers_lines(g, m, 6, {"lib/q.py": "v1"})
    assert got == [
        "sql  lib/q.py:5",
        "  load (lines 15, 18) [v1]  <-  module level of run.py",          # the line sits with its caller
        "  module level of lib/q.py [v1]: lines 40 (src = ...), 55, 60",   # one line per file, in line order
    ]
    assert not any("[]" in line for line in got)                           # no empty version


def test_module_level_callers_and_a_function_nothing_calls(tmp_path: Path) -> None:
    g = bb.Graph(callers_index(tmp_path))
    (load,) = [x for x in g.by_id.values() if x.name == "load"]
    assert bb.callers_lines(g, load, 6, {})[1:] == ["  module level of run.py: line 7"]
    (lonely,) = [x for x in g.by_id.values() if x.name == "lonely"]
    assert bb.callers_lines(g, lonely, 6, {}) == ["lonely  lib/q.py:80", "  (no callers)"]
