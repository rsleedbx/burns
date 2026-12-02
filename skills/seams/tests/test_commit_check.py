"""commit_check.py: the edit hooks' checks before `git commit`, for files changed outside Write/Edit."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE / "scripts"), str(HERE.parents[0] / "reuse" / "scripts"), str(HERE.parents[0] / "nodup" / "scripts")]
import commit_check as cc  # noqa: E402

CALL = 'import requests\n\n\ndef {name}(region):\n    r = requests.get(f"https://orders.example.com/api?r={{region}}")\n' \
       '    return r.json()["orders"]\n'


def repo() -> Path:
    root = Path(tempfile.mkdtemp())
    for f in ("a.py", "b.py"):
        (root / f).write_text(CALL.format(name=f[0] + "_orders"))
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q"], ["add", "a.py", "b.py"], ["commit", "-q", "--no-verify", "-m", "init"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True, env=env, capture_output=True)
    return root


class CommitCheck(unittest.TestCase):
    def setUp(self):
        told = tempfile.mktemp()
        self.told = mock.patch("seams_hook.TOLD", Path(told))
        self.told.start()
        self.no_dup = mock.patch("dup_guard.matches", return_value=([], []))
        self.no_dup.start()

    def tearDown(self):
        self.told.stop()
        self.no_dup.stop()

    def event(self, command: str, cwd: Path) -> dict:
        return {"tool_name": "Bash", "session_id": "s", "cwd": str(cwd), "tool_input": {"command": command}}

    def test_only_a_git_commit_is_checked(self):
        root = repo()
        (root / "c.py").write_text(CALL.format(name="c_orders"))
        self.assertEqual(cc.check(self.event("git status && git add c.py", root)), "")
        self.assertEqual(cc.check({**self.event("git commit -m x", root), "tool_name": "Write"}), "")

    def test_the_commit_folder_from_git_c_or_cd(self):
        self.assertEqual(cc.where("git -C /tmp/x commit -m y", "/"), Path("/tmp/x").resolve())
        self.assertEqual(cc.where("cd /tmp/a && git add f && git commit -m y", "/"), Path("/tmp/a").resolve())
        self.assertEqual(cc.where("git commit -m y", "/tmp"), Path("/tmp").resolve())

    def test_a_scripted_file_that_spreads_a_concern_is_refused_once(self):
        root = repo()
        (root / "c.py").write_text(CALL.format(name="c_orders"))   # written by a script: no edit hook saw it
        reason = cc.check(self.event("git add c.py && git commit -m c", root))
        self.assertIn("c.py", reason)
        self.assertIn("host:orders.example.com", reason)
        self.assertEqual(cc.check(self.event("git add c.py && git commit -m c", root)), "")   # said once

    def test_a_commit_without_code_changes_is_silent(self):
        root = repo()
        (root / "notes.md").write_text("x\n")
        self.assertEqual(cc.check(self.event("git add notes.md && git commit -m n", root)), "")

    def test_main_never_fails_a_commit(self):
        with mock.patch.object(cc, "check", side_effect=RuntimeError("bug")), \
                mock.patch("sys.stdin", mock.Mock(read=lambda: json.dumps({}))):
            self.assertEqual(cc.main(), 0)


if __name__ == "__main__":
    unittest.main()
