"""install.py into a throwaway ~/.claude."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install


@pytest.fixture
def claude(tmp_path, monkeypatch):
    c = tmp_path / ".claude"
    for name, value in {"CLAUDE": c, "SKILLS": c / "skills", "SETTINGS": c / "settings.json",
                        "DATA": c / "reuse-first"}.items():
        monkeypatch.setattr(install, name, value)
    return c


def test_install_links_hooks_env_and_repos_json(claude):
    (claude).mkdir()
    (claude / "settings.json").write_text(json.dumps({"env": {"KEEP": "1"}}))
    assert install.main([]) == 0
    s = json.loads((claude / "settings.json").read_text())
    assert s["env"] == {"KEEP": "1", "REUSE_FIRST_GLOBAL": "1"}
    cmds = [h["command"] for ms in s["hooks"].values() for m in ms for h in m["hooks"]]
    assert len(cmds) == len(install.HOOKS)
    assert (claude / "skills" / "nodup").is_symlink() and (claude / "reuse-first" / "repos.json").is_file()
    assert len(list(claude.glob("settings.json.*.bak"))) == 1


def test_a_second_run_changes_nothing(claude):
    install.main([])
    before = (claude / "settings.json").read_text()
    assert install.main([]) == 0
    assert (claude / "settings.json").read_text() == before
    assert not list(claude.glob("settings.json.*.bak"))   # first run had no settings file to back up


def test_an_existing_folder_needs_replace(claude):
    (claude / "skills" / "nodup").mkdir(parents=True)
    assert install.main([]) == 1
    assert install.main(["--replace"]) == 0
    assert (claude / "skills" / "nodup").is_symlink()
    assert list(claude.glob("skills-backup-*/nodup"))


def test_check_reports_missing(claude, capsys):
    assert install.main(["--check"]) == 1
    assert "NO  env REUSE_FIRST_GLOBAL=1" in capsys.readouterr().out


def test_repo_lists_a_repo_once_and_keeps_a_listed_name(claude, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    install.main([])
    f = claude / "reuse-first" / "repos.json"
    data = json.loads(f.read_text())
    data["repos"] = {"mine": "~/src/mine"}
    f.write_text(json.dumps(data))
    assert install.main(["--repo", f"mine={tmp_path}/other", "--repo", f"app={tmp_path}/src/app"]) == 0
    assert json.loads(f.read_text())["repos"] == {"mine": "~/src/mine", "app": "~/src/app"}
    with pytest.raises(SystemExit):
        install.main(["--repo", "noequals"])
