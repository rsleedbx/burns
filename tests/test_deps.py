"""deps.py on throwaway repos: bare remotes in a temp folder, clones next to them."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deps


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def make_remote(tmp: Path, name: str, manifest: dict | None = None) -> Path:
    """A bare repo at tmp/remotes/<name>.git with one commit (and a deps.json when given)."""
    work = tmp / "seed" / name
    work.mkdir(parents=True)
    sh(work, "git", "init", "-q", "-b", "main")
    (work / "README").write_text(name)
    if manifest is not None:
        (work / "deps.json").write_text(json.dumps(manifest))
    sh(work, "git", "add", ".")
    sh(work, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "first")
    bare = tmp / "remotes" / f"{name}.git"
    sh(tmp, "git", "clone", "-q", "--bare", str(work), str(bare))
    return bare


def push_commit(tmp: Path, name: str) -> None:
    work = tmp / "seed" / name
    (work / "more").write_text("x")
    sh(work, "git", "add", ".")
    sh(work, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "more")
    sh(work, "git", "push", "-q", str(tmp / "remotes" / f"{name}.git"), "main")


def mark(tmp: Path, label: str) -> list[str]:
    """A setup command that appends its label to tmp/log."""
    return ["{python}", "-c", f"open({str(tmp / 'log')!r}, 'a').write({label!r} + '\\n')"]


def entry(tmp: Path, name: str, **kw) -> dict:
    return {"name": name, "remote": str(tmp / "remotes" / f"{name}.git"), "path": str(tmp / "co" / name), **kw}


def app(tmp: Path, manifest: dict) -> Path:
    repo = tmp / "app"
    repo.mkdir()
    (repo / "deps.json").write_text(json.dumps(manifest))
    return repo


def log(tmp: Path) -> list[str]:
    f = tmp / "log"
    return f.read_text().split() if f.exists() else []


def run(repo: Path | list[Path], *flags: str) -> int:
    repos = repo if isinstance(repo, list) else [repo]
    return deps.main([*map(str, repos), *flags])


def test_clones_then_sets_up_needs_first(tmp_path):
    make_remote(tmp_path, "lib", {"setup": mark(tmp_path, "lib")})       # the dep says how it is set up
    make_remote(tmp_path, "tool", {"repos": [entry(tmp_path, "lib")]})
    repo = app(tmp_path, {"repos": [entry(tmp_path, "tool", setup=mark(tmp_path, "tool"))], "setup": mark(tmp_path, "app")})
    assert run(repo) == 0
    assert (tmp_path / "co" / "tool" / "README").is_file() and (tmp_path / "co" / "lib" / "README").is_file()
    assert log(tmp_path) == ["lib", "tool", "app"]


def test_fast_forwards_a_clean_checkout(tmp_path, capsys):
    make_remote(tmp_path, "lib")
    repo = app(tmp_path, {"repos": [entry(tmp_path, "lib")]})
    run(repo)
    push_commit(tmp_path, "lib")
    assert run(repo) == 0
    assert "fast-forwarded 1 commit(s)" in capsys.readouterr().out
    assert (tmp_path / "co" / "lib" / "more").is_file()


def test_leaves_changed_or_other_branch_checkouts(tmp_path, capsys):
    make_remote(tmp_path, "lib")
    repo = app(tmp_path, {"repos": [entry(tmp_path, "lib")]})
    run(repo)
    co = tmp_path / "co" / "lib"
    push_commit(tmp_path, "lib")
    (co / "README").write_text("edited")
    run(repo)
    assert "1 changed file(s); left as is" in capsys.readouterr().out
    assert not (co / "more").exists()
    sh(co, "git", "checkout", "-q", "--", "README")
    sh(co, "git", "checkout", "-q", "-b", "work")
    run(repo)
    assert "on work, not main" in capsys.readouterr().out
    assert not (co / "more").exists()


def test_a_repo_two_repos_need_is_set_up_once(tmp_path):
    make_remote(tmp_path, "lib", {"setup": mark(tmp_path, "lib")})
    a = app(tmp_path, {"repos": [entry(tmp_path, "lib")], "setup": mark(tmp_path, "a")})
    b = tmp_path / "b"
    b.mkdir()
    (b / "deps.json").write_text(json.dumps({"repos": [entry(tmp_path, "lib")], "setup": mark(tmp_path, "b")}))
    assert run([a, b]) == 0
    assert log(tmp_path) == ["lib", "a", "b"]


def test_a_loop_is_reported_not_followed(tmp_path, capsys):
    make_remote(tmp_path, "x", {"repos": [entry(tmp_path, "y")]})
    make_remote(tmp_path, "y", {"repos": [entry(tmp_path, "x")]})
    repo = app(tmp_path, {"repos": [entry(tmp_path, "x")]})
    assert run(repo) == 0
    assert "needed in a loop (app -> x -> y -> x)" in capsys.readouterr().out


def test_check_changes_nothing(tmp_path, capsys):
    make_remote(tmp_path, "lib", {"check": mark(tmp_path, "checked"), "setup": mark(tmp_path, "lib")})
    repo = app(tmp_path, {"repos": [entry(tmp_path, "lib")]})
    assert run(repo, "--check") == 1
    assert "not cloned" in capsys.readouterr().out and not (tmp_path / "co" / "lib").exists()
    run(repo)
    assert run(repo, "--check") == 0
    assert log(tmp_path) == ["lib", "checked"]


def test_optional_needs_all_and_env_overrides_path(tmp_path, monkeypatch, capsys):
    make_remote(tmp_path, "big")
    make_remote(tmp_path, "lib", {"setup": ["{python}", "-c", (f"import os; open({str(tmp_path / 'log')!r}, 'a')"
                                            ".write(os.environ['LIB_HOME'] + '\\n')")]})
    monkeypatch.setenv("LIB_HOME", str(tmp_path / "elsewhere" / "lib"))
    repo = app(tmp_path, {"repos": [entry(tmp_path, "big", optional=True), entry(tmp_path, "lib", env="LIB_HOME")]})
    assert run(repo) == 0
    assert "optional; --all clones it" in capsys.readouterr().out and not (tmp_path / "co" / "big").exists()
    assert log(tmp_path) == [str(tmp_path / "elsewhere" / "lib")]
    run(repo, "--all", "--no-setup")
    assert (tmp_path / "co" / "big" / "README").is_file()


def test_failed_clone_and_bad_entry_fail_the_run(tmp_path, capsys):
    repo = app(tmp_path, {"repos": [{"name": "gone", "remote": str(tmp_path / "nope.git"),
                                     "path": str(tmp_path / "co" / "gone")}, {"name": "noremote"}]})
    assert run(repo) == 1
    out = capsys.readouterr().out
    assert "clone of" in out and "needs 'name' and 'remote'" in out


def test_remote_forms():
    assert deps.remote_url("owner/repo") == "https://github.com/owner/repo.git"
    assert deps.remote_url("https://x/y.git") == "https://x/y.git"
    assert deps.remote_url("git@github.com:o/r.git") == "git@github.com:o/r.git"


def test_path_fill():
    assert deps.fill(["{path:lib}/x", "{python}"], {"lib": Path("/l")}) == ["/l/x", sys.executable]


@pytest.mark.parametrize("text", ['[1]', '{"repos": 3}'])
def test_a_bad_manifest_is_refused(tmp_path, text):
    (tmp_path / "deps.json").write_text(text)
    with pytest.raises(ValueError):
        deps.read_manifest(tmp_path)


def test_a_repo_given_and_needed_is_not_cloned_again(tmp_path):
    make_remote(tmp_path, "lib", {"setup": mark(tmp_path, "lib")})
    lib = tmp_path / "co" / "lib"
    sh(tmp_path, "git", "clone", "-q", str(tmp_path / "remotes" / "lib.git"), str(lib))
    repo = app(tmp_path, {"repos": [entry(tmp_path, "lib", path=str(tmp_path / "other"))], "setup": mark(tmp_path, "app")})
    assert run([lib, repo]) == 0
    assert not (tmp_path / "other").exists()
    assert log(tmp_path) == ["lib", "app"]
