"""nodup: the duplicate hook, the judge, the backlog and copied blocks (stdlib + pytest; needs git)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REUSE = Path(__file__).resolve().parents[2] / "reuse"
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "scripts"), str(REUSE / "scripts"), str(REUSE / "tests")]
import backlog  # noqa: E402
import copied_blocks as cb  # noqa: E402
import dup_guard  # noqa: E402
import judge  # noqa: E402
import reuse_index as ri  # noqa: E402
import vendor  # noqa: E402
from test_reuse import (  # noqa: E402  the shared fixtures' data and helpers
    ENUM,
    ME_A,
    SKILL_MD,
    git_repo,
    reuse_env,
)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """reuse_env, plus the hook's, backlog's and judge's files in tmp_path; the judge never answers."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(dup_guard, "PENDING", cache / "pending.json")
    monkeypatch.setattr(dup_guard, "APPROVED", cache / "approved.jsonl")
    monkeypatch.setattr(dup_guard, "JUDGED", cache / "judged-out.jsonl")
    monkeypatch.setattr(dup_guard, "REMINDED", cache / "reminded.json")
    monkeypatch.setattr(backlog, "BACKLOG", cache / "backlog.json")
    monkeypatch.setattr(judge, "CACHE_FILE", cache / "judge.json")
    monkeypatch.setattr(judge, "DOWN_FILE", cache / "judge-down.json")
    monkeypatch.setattr(judge, "call", lambda a, b, p, kind="code", path="": None)  # no network: the judge can't answer
    monkeypatch.setattr(judge, "config", lambda: {"enabled": True, "profiles": ["ws-a", "ws-b"], "path": judge.PATH})
    return reuse_env(tmp_path, monkeypatch)


def run_pre(event: dict, capsys: pytest.CaptureFixture[str]) -> dict | None:
    dup_guard.pre(event)
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else None


def test_hook_asks_with_the_reason_then_remembers_an_approval(env: Path, capsys) -> None:
    target = env / "new.py"
    event = {"tool_name": "Write", "tool_input": {"file_path": str(target), "content": ME_A}}
    got = run_pre(event, capsys)
    assert got and got["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert "databricks current-user me" in got["hookSpecificOutput"]["permissionDecisionReason"]
    assert "lib.py" in got["hookSpecificOutput"]["permissionDecisionReason"]
    target.write_text(ME_A)  # the user approved; the write happened
    dup_guard.post(event)
    assert dup_guard.APPROVED.read_text().count("current_user") >= 1
    target.unlink()
    assert run_pre(event, capsys) is None  # the approved pair isn't asked about again


def test_hook_is_silent_for_new_unlike_code(env: Path, capsys) -> None:
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "other.py"), "content": ENUM}}
    assert run_pre(event, capsys) is None


def test_hook_asks_before_editing_a_vendored_copy(env: Path, capsys) -> None:
    src = env / "helper.py"
    src.write_text("def helper():\n    return 1\n")
    vendor.register("helper", [src], "a test unit")
    vendor.add(env, "helper", "vendored")
    copy = env / "vendored" / "helper.py"
    event = {"tool_name": "Edit", "tool_input": {"file_path": str(copy), "old_string": "1", "new_string": "2"}}
    got = run_pre(event, capsys)
    assert got and "vendored copy of shared unit 'helper'" in got["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_current_vendored_copy_is_not_a_match_for_its_master(env: Path) -> None:
    src = env / "lib.py"   # the fixture's code: a copy of it is a match unless it is a recorded vendored copy
    vendor.register("lib", [src], "a test unit")
    rel = vendor.add(env, "lib", "vendored")[0]
    text = (env / rel).read_text()
    assert dup_guard.matches(env, rel, env / rel, "", text) == ([], [])
    lines, _ = dup_guard.matches(env, "plain.py", env / "plain.py", "", vendor.strip_header(text))
    assert lines   # the same code outside a recorded copy is a match
    edited = text.replace("current-user", "current-user  ")
    assert dup_guard.matches(env, rel, env / rel, "", edited)[0]   # an edited copy (drift) is checked again


def test_hook_never_raises(capsys) -> None:
    sys_stdin = sys.stdin
    try:
        import io

        sys.stdin = io.StringIO("not json")
        assert dup_guard.main() == 0
    finally:
        sys.stdin = sys_stdin


SLUG_OLD = """def slugify(text):
    out = []
    for ch in text.lower():
        out.append(ch if ch.isalnum() else "-")
    return "".join(out).strip("-")
"""
SLUG_NEW = """def slugify(s: str) -> str:
    import re
    s = re.sub(r"[^a-z0-9]+", "-", s.lower())
    s = s.strip("-")
    return s or "untitled"
"""


def fake_judge(monkeypatch: pytest.MonkeyPatch, choice: str, dup: float, seen: list | None = None,
               overlap: float = 0.0) -> None:
    def call(a, b, p, kind="code", path=""):
        if seen is not None:
            seen.append(p)
        return {"choice": choice, "duplicate": dup, "overlap": overlap}
    monkeypatch.setattr(judge, "call", call)


def test_judge_drops_a_match_it_calls_different(env: Path, capsys, monkeypatch) -> None:
    fake_judge(monkeypatch, "overlap", 0.05)
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "new.py"), "content": ME_A}}
    assert run_pre(event, capsys) is None
    assert "current_user" in dup_guard.JUDGED.read_text()  # logged, so the judge can be checked


def test_judge_keeps_a_match_it_calls_duplicate(env: Path, capsys, monkeypatch) -> None:
    fake_judge(monkeypatch, "duplicate", 0.9)
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "new.py"), "content": ME_A}}
    got = run_pre(event, capsys)
    assert got and "judged duplicate 90%" in got["hookSpecificOutput"]["permissionDecisionReason"]


def test_judge_finds_one_job_in_different_words(env: Path, capsys, monkeypatch) -> None:
    (env / "text.py").write_text(SLUG_OLD)
    ri.build()
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "slug.py"), "content": SLUG_NEW}}
    assert run_pre(event, capsys) is None  # the rule alone misses it
    judge.DOWN_FILE.unlink()  # that run marked both profiles down (the stub can't answer)
    fake_judge(monkeypatch, "duplicate", 0.85)
    got = run_pre(event, capsys)
    assert got and "same job by meaning" in got["hookSpecificOutput"]["permissionDecisionReason"]


def test_judge_falls_back_to_the_next_profile(env: Path, monkeypatch) -> None:
    seen: list[str] = []

    def call(a, b, p, kind="code", path=""):
        seen.append(p)
        return None if p == "ws-a" else {"choice": "different", "duplicate": 0.0}
    monkeypatch.setattr(judge, "call", call)
    assert judge.judge("a", "b")["profile"] == "ws-b"  # type: ignore[index]
    judge.judge("c", "d")
    assert seen == ["ws-a", "ws-b", "ws-b"]  # the failing profile is skipped a while


def test_judge_is_off_without_profiles(monkeypatch) -> None:
    monkeypatch.setattr(judge.ri, "load_config", lambda: {})
    assert judge.config()["enabled"] is False
    monkeypatch.setattr(judge.ri, "load_config", lambda: {"judge": {"profiles": ["w"], "path": "/x"}})
    assert judge.config() == {"enabled": True, "profiles": ["w"], "path": "/x"}


def test_backlog_clusters_a_report_and_a_reminder_once(env: Path, capsys, monkeypatch) -> None:
    (env / "a.py").write_text("import json, subprocess\n\n" + ME_A)
    (env / "lib").mkdir()
    (env / "lib" / "me.py").write_text("import json, subprocess\n\n" + ME_A.replace("current_user", "user_of"))
    rows = ri.all_rows(ri.build())
    idf = ri.idf_table(rows)
    fake_judge(monkeypatch, "duplicate", 0.9)
    found = backlog.pairs(rows, idf, "repo")
    cl = backlog.clusters(found, backlog.judged(found))
    assert len(cl) == 1 and len(cl[0]["members"]) == 3  # lib.py, a.py, lib/me.py: one group
    assert cl[0]["keep"]["path"] == "lib/me.py"  # the lib folder's copy is the one to keep
    md = backlog.render("repo", cl, {"duplicate": 3}, {"built": "now", "source": "test"}, False)
    assert "**keep**: `user_of` in `lib/me.py:3`" in md and "Fix as you go" in md
    backlog.save("repo", cl, {"built": "now"})
    event = {"session_id": "s1", "tool_name": "Edit", "tool_input": {"file_path": str(env / "a.py")}}
    dup_guard.post(event)
    out = json.loads(capsys.readouterr().out)
    assert "known duplicate cluster" in out["hookSpecificOutput"]["additionalContext"]
    dup_guard.post(event)
    assert capsys.readouterr().out.strip() == ""  # once per file per session


def test_overlap_and_different_stay_out_of_clusters(env: Path, monkeypatch) -> None:
    (env / "a.py").write_text("import json, subprocess\n\n" + ME_A)
    rows = ri.all_rows(ri.build())
    fake_judge(monkeypatch, "overlap", 0.1)
    found = backlog.pairs(rows, ri.idf_table(rows), "repo")
    assert found and backlog.clusters(found, backlog.judged(found)) == []


def test_a_repo_you_edit_in_is_indexed_and_remembered(env: Path, tmp_path: Path, capsys, monkeypatch) -> None:
    other = git_repo(tmp_path / "other")
    (other / "x.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(other), "add", "."], check=True)
    event = {"tool_name": "Write", "tool_input": {"file_path": str(other / "new.py"), "content": ME_A}}
    got = run_pre(event, capsys)
    assert got and "lib.py" in got["hookSpecificOutput"]["permissionDecisionReason"]  # compared with the known repos
    assert ri.seen_repos() == {"other": str(other)}
    assert "other" in {r["name"] for r in ri.build()["repos"].values()}  # and indexed from now on


def test_reminders_in_any_reported_repo_but_info_only(env: Path, monkeypatch) -> None:
    cl = [{"members": [{"repo": "repo", "path": "a.py", "name": "f", "line": 1, "lines": 5}], "keep": {}}]
    backlog.save("repo", cl, {"built": "now"})
    assert backlog.reminders("repo", "a.py") == cl
    ri.CONFIG.write_text(json.dumps({"repos": {"repo": str(env)}, "info_only": ["repo"]}))
    assert backlog.reminders("repo", "a.py") == []


def test_hook_asks_before_a_skill_that_repeats_one(env: Path, capsys, monkeypatch) -> None:
    (env / ".claude/skills/chrome-session").mkdir(parents=True)
    (env / ".claude/skills/chrome-session/SKILL.md").write_text(SKILL_MD)
    ri.build()
    new = SKILL_MD.replace("chrome-session", "browser-login").replace("Open a page", "Open pages from a script")
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "skills/browser-login/SKILL.md"), "content": new}}
    fake_judge(monkeypatch, "duplicate", 0.8, overlap=0.1)
    got = run_pre(event, capsys)
    assert got and "existing skill `chrome-session`" in got["hookSpecificOutput"]["permissionDecisionReason"]
    judge.CACHE_FILE.unlink()  # a new verdict, not the cached one
    fake_judge(monkeypatch, "different", 0.05, overlap=0.1)
    assert run_pre(event, capsys) is None


# ---- seams: where code belongs ----
def test_jscpd_ignore_has_the_defaults_and_the_repo_globs():
    g = cb.ignore_globs({"ignore": {"r": ["plugins/*"]}, "jscpd_ignore": {"r": ["**/cases/**"]}}, "r")
    assert "**/tests/**" in g and "**/plugins/*" in g and "**/cases/**" in g


def test_jscpd_section_lists_file_pairs_and_blocks():
    clones = [{"format": "python", "lines": 30, "a": ("a.py", 1, 30), "b": ("b.py", 5, 34)},
              {"format": "python", "lines": 12, "a": ("a.py", 40, 51), "b": ("a.py", 60, 71)}]
    md = cb.render(clones)
    assert "2 blocks copied (2 python), 42 lines" in md
    assert "| 30 | `a.py` | `b.py` |" in md and "| 12 | `a.py` | (the same file) |" in md
    assert "`a.py:1-30` ~ `b.py:5-34`" in md
    assert "Not run: no node." in cb.render([], "no node")


def test_without_node_it_asks_and_installs_only_on_yes(monkeypatch):
    monkeypatch.setattr(cb.shutil, "which", lambda n: "/usr/bin/brew" if n == "brew" else None)
    monkeypatch.setattr(cb.platform, "system", lambda: "Darwin")
    ran = []
    monkeypatch.setattr(cb.subprocess, "run", lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    monkeypatch.setattr(cb.sys.stdin, "isatty", lambda: False, raising=False)
    why = cb.ensure_node()                      # not a terminal: no question, the report says how
    assert "Ask before installing it: brew install node" in why and ran == []
    why = cb.ensure_node(ask=lambda q: False)   # asked, said no
    assert "Ask before installing" in why and ran == []
    cb.ensure_node(ask=lambda q: True)          # asked, said yes: installs (npx still missing here: reported)
    assert ran == [["brew", "install", "node"]]


def test_a_worktree_copy_is_one_member_and_another_repos_keeper_says_vendor(env: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "-C", str(env), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"],
                   check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(env), "worktree", "add", "-q", "-b", "feature", str(wt)], check=True)
    cfg = json.loads(ri.CONFIG.read_text())
    cfg["repos"]["wt"] = str(wt)
    ri.CONFIG.write_text(json.dumps(cfg))
    data = ri.build()
    rows = ri.one_per_clone(data, ri.all_rows(data))
    me = [r for r in rows if r["name"] == "_me"]
    assert len(me) == 1 and me[0]["root"] == str(env) and me[0]["also"] == ["feature"]
    keep = {"repo": "shared-lib", "path": "lib/me.py", "name": "_me", "line": 1, "lines": 6, "doc": "who am I"}
    mine = {"repo": "repo", "path": "lib.py", "name": "_me", "line": 3, "lines": 6, "doc": "", "also": ["feature"]}
    md = backlog.render("repo", [{"members": [keep, mine], "keep": keep, "names": ["_me"], "why": []}],
                        {"duplicate": 1}, {"built": "now", "source": "here"}, False)
    assert "(also on feature)" in md and "vendor register" in md and "no copy is in a shared module" not in md


def test_with_keeps_only_the_blocks_copied_between_repos(tmp_path: Path, monkeypatch) -> None:
    import copied_blocks
    root, other = tmp_path / "mine", tmp_path / "theirs"
    root.mkdir()
    other.mkdir()
    dup = {"format": "python", "lines": 12}

    def fake_run(cmd, **kw):
        out = Path(cmd[cmd.index("--output") + 1])
        (out / "jscpd-report.json").write_text(json.dumps({"duplicates": [
            {**dup, "firstFile": {"name": "a.py", "start": 1, "end": 12},
             "secondFile": {"name": str(other / "b.py"), "start": 5, "end": 16}},   # mine ~ theirs: kept
            {**dup, "firstFile": {"name": "a.py", "start": 1, "end": 12},
             "secondFile": {"name": "../theirs/e.py", "start": 2, "end": 13}},      # outside, named relative: kept
            {**dup, "firstFile": {"name": "a.py", "start": 1, "end": 12},
             "secondFile": {"name": "c.py", "start": 1, "end": 12}},                # mine ~ mine: left out
            {**dup, "firstFile": {"name": str(other / "b.py"), "start": 1, "end": 12},
             "secondFile": {"name": str(other / "d.py"), "start": 1, "end": 12}}]}))  # theirs ~ theirs: left out
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(copied_blocks.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(copied_blocks.subprocess, "run", fake_run)
    clones, why = copied_blocks.run(root, [], others=[other], label=lambda p: f"theirs:{p.name}")
    assert why == "" and [(c["a"][0], c["b"][0]) for c in clones] == [("a.py", "theirs:b.py"), ("a.py", "theirs:e.py")]
    assert "## Copied from other repos" in copied_blocks.render(clones, title="Copied from other repos (jscpd, --with)")


def test_hook_steps_aside_for_the_session_repos_own_guard(env: Path, tmp_path: Path, capsys, monkeypatch) -> None:
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "new.py"), "content": ME_A}, "cwd": str(env)}
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    assert run_pre(event, capsys)                                    # no guard of its own: this hook asks
    (env / ".claude").mkdir()
    (env / ".claude/settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write|Edit",
        "hooks": [{"type": "command", "command": 'python3 -I "$CLAUDE_PROJECT_DIR/.claude/skills/x/reuse_hook.py"'}]}]}}))
    assert run_pre(event, capsys) is None                            # the repo's guard checks it
    other = git_repo(tmp_path / "elsewhere")
    away = {**event, "tool_input": {"file_path": str(other / "new.py"), "content": ME_A}}
    assert dup_guard.repo_guard(away, other / "new.py") == ""        # a file in another repo: still checked here
    monkeypatch.setattr(dup_guard, "__file__", str(env / ".claude/skills/x/dup_guard.py"))
    assert dup_guard.repo_guard(event, env / "new.py") == ""         # this script is the repo's own copy


def test_hook_keeps_its_check_beside_the_shared_repo_hook(env: Path, capsys, monkeypatch) -> None:
    event = {"tool_name": "Write", "tool_input": {"file_path": str(env / "new.py"), "content": ME_A}, "cwd": str(env)}
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    (env / ".claude").mkdir()
    (env / ".claude/settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write|Edit",
        "hooks": [{"type": "command", "command": 'python3 -I "$CLAUDE_PROJECT_DIR/bin/x/scripts/repo_reuse_hook.py"'}]}]}}))
    monkeypatch.delenv("REUSE_FIRST_GLOBAL", raising=False)
    assert run_pre(event, capsys) is None                            # without the env var: that hook checks it
    monkeypatch.setenv("REUSE_FIRST_GLOBAL", "1")
    assert run_pre(event, capsys)                                    # it stands aside; this one asks


def test_seams_places_a_cluster_and_the_report_keeps_a_trend(tmp_path: Path, monkeypatch) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
    import seams
    monkeypatch.setattr(seams, "CACHE", tmp_path / "seams.json")
    monkeypatch.setattr(seams, "_MEM", None)
    root = git_repo(tmp_path / "r")
    conn = ("import psycopg\n\n\ndef {n}(tok):\n    c = psycopg.connect(password=tok)\n    c.autocommit = True\n"
            "    return c\n")
    (root / "lib").mkdir()
    (root / "lib" / "shared.py").write_text(conn.format(n="connect"))
    (root / "a.py").write_text(conn.format(n="open_a"))
    (root / "b.py").write_text(conn.format(n="open_b"))
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    member = lambda p, n: {"repo": "r", "path": p, "name": n, "line": 4, "lines": 4, "doc": ""}  # noqa: E731
    cl = [{"members": [member("a.py", "open_a"), member("b.py", "open_b")], "keep": member("a.py", "open_a"),
           "names": ["open_a", "open_b"], "why": []}]
    assert backlog.place_with_seams(cl, root, "r") == 1
    assert cl[0]["seams"] == {"things": ["lib:psycopg.connect"], "owner": "lib/shared.py", "functions": ["connect"],
                              "in_cluster": False}   # the shared module owns it: call that, keep neither copy
    md = backlog.render("r", cl, {"duplicate": 1}, {"built": "2026-11-21T00:00:00Z", "source": "t"}, False)
    assert "where it belongs (seams): `lib/shared.py` (connect) owns lib:psycopg.connect: none of the copies" in md
    hist = tmp_path / "r.seams.jsonl"
    first = backlog.structure(root, "r", {"built": "2026-11-20T00:00:00Z", "source": "t"}, hist)
    assert "First report" in first and "| concerns spread over files | 1 |" in first
    second = backlog.structure(root, "r", {"built": "2026-11-21T00:00:00Z", "source": "t"}, hist)
    assert "Change since the last report (2026-11-20)" in second and len(hist.read_text().splitlines()) == 2


def test_the_report_counts_code_apart_from_text_constants_and_migrations(env: Path) -> None:
    def m(path, name, lines, kind="function"):
        return {"repo": "r", "path": path, "name": name, "line": 1, "lines": lines, "doc": "", "kind": kind}

    def c(*ms):
        return {"members": list(ms), "keep": ms[0], "kind": backlog.kind_of(list(ms)), "names": [ms[0]["name"]],
                "why": []}
    cl = [c(m("docs/a.md", "File Changes", 2, "doc"), m("docs/b.md", "File Changes", 2, "doc")),
          c(m("db/migrations/versions/1.py", "SCHEMA", 1, "const"), m("db/migrations/versions/2.py", "SCHEMA", 1,
                                                                      "const")),
          c(m("a.py", "load", 20), m("b.py", "load", 18), m("c.py", "load", 19)),
          c(m("a.py", "ok", 3), m("b.py", "ok", 3)),
          c(m("a.py", "URL", 1, "const"), m("b.py", "URL", 1, "const"))]
    assert [x["kind"] for x in cl] == ["text", "migration", "code", "small", "const"]
    order = list(backlog.KINDS)
    cl.sort(key=lambda x: order.index(x["kind"]))
    md = backlog.render("r", cl, {"duplicate": 5}, {"built": "now", "source": "t"}, False)
    assert "**3 copies in 1 clusters of functions of 6 or more lines, 2 of which could go**" in md
    assert md.index("# Functions of 6") < md.index("# Small functions") < md.index("# Database migrations")
    backlog.save("r", cl, {"built": "now", "source": "t"})
    assert backlog.reminders("r", "db/migrations/versions/1.py") == []   # a migration stays as it is
    assert backlog.reminders("r", "a.py")


def test_review_checks_a_merged_prs_new_functions_and_says_when_it_cant(env: Path, tmp_path: Path, monkeypatch,
                                                                        capsys) -> None:
    import review
    git = ["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "base"], check=True)
    (env / "tool.py").write_text("import json, subprocess\n\n" + ME_A)   # like lib.py's _me
    (env / "tests").mkdir()
    (env / "tests" / "test_tool.py").write_text("import json, subprocess\n\n" + ME_A)
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "merged"], check=True)
    sha = subprocess.run(git[:3] + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    prs = [{"number": 7, "title": "a tool", "mergeCommit": {"oid": sha},
            "files": [{"path": "tool.py"}, {"path": "tests/test_tool.py"}]}]
    monkeypatch.setattr(review, "merged_prs", lambda root, after: prs)
    out = tmp_path / "review.md"
    assert review.run("1d", ["repo"], out) == 0
    md = out.read_text()
    assert "## repo #7: a tool" in md and "`current_user` (new in tool.py)" in md and "lib.py" in md
    assert "1 new function(s) in 1 code file(s)" in md   # the test file is left out
    prs[0]["mergeCommit"]["oid"] = "0" * 40
    assert review.run("1d", ["repo"], out) == 1 and "could not diff" in out.read_text()
    first = subprocess.run(git[:3] + ["rev-list", "--max-parents=0", "HEAD"], capture_output=True, text=True)
    prs[0]["mergeCommit"]["oid"] = first.stdout.strip()   # a root commit: no parent to diff with
    assert review.run("1d", ["repo"], out) == 1 and "could not diff" in out.read_text()

    def fails(root, after):
        raise RuntimeError("gh: not logged in")
    monkeypatch.setattr(review, "merged_prs", fails)
    assert review.run("1d", ["repo", "gone"], out) == 1
    md = out.read_text()
    assert "could not list merged PRs" in md and "gone: not checked out" in md


def test_the_same_file_in_a_worktree_of_the_clone_is_not_a_match(env: Path, tmp_path: Path) -> None:
    (env / "tool.py").write_text("import json, subprocess\n\n" + ME_A)
    subprocess.run(["git", "-C", str(env), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"],
                   check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(env), "worktree", "add", "-q", "-b", "feature", str(wt)], check=True)
    (env / "other").mkdir()
    (env / "other" / "tool.py").write_text("import json, subprocess\n\n" + ME_A)   # a copy elsewhere still matches
    cfg = json.loads(ri.CONFIG.read_text())
    cfg["repos"]["wt"] = str(wt)
    ri.CONFIG.write_text(json.dumps(cfg))
    ri.build()
    lines, pairs = dup_guard.matches(env, "tool.py", env / "tool.py", "", (env / "tool.py").read_text(),
                                     use_judge=False)
    assert pairs and not any(b.startswith("wt:tool.py") for _, b in pairs)
    assert any(b == "repo:other/tool.py:current_user" for _, b in pairs)


def test_review_leaves_out_a_copy_the_merge_records_as_vendored(env: Path, tmp_path: Path, monkeypatch) -> None:
    import review
    git = ["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "base"], check=True)
    (env / "tool.py").write_text("import json, subprocess\n\n" + ME_A)
    (env / ".vendored.json").write_text(json.dumps({"copies": [{"dest": "tool.py", "unit": "u"}]}))
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "merged"], check=True)
    (env / ".vendored.json").unlink()   # the checkout moved on (another branch): the merge's record counts
    sha = subprocess.run(git[:3] + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(review, "merged_prs", lambda root, after: [
        {"number": 8, "title": "vendor a unit", "mergeCommit": {"oid": sha}, "files": [{"path": "tool.py"}]}])
    out = tmp_path / "review.md"
    assert review.run("1d", ["repo"], out, use_judge=False) == 0
    assert "0 new function(s) in 0 code file(s)" in out.read_text()


def test_a_function_a_pr_moved_does_not_match_its_old_place_in_a_checkout_behind(env: Path) -> None:
    (env / "old.py").write_text("import json, subprocess\n\n" + ME_A)   # the index has it here (checkout behind)
    ri.build()
    new = "import json, subprocess\n\n" + ME_A
    lines, pairs = dup_guard.matches(env, "new.py", env / "new.py", "", new, use_judge=False,
                                     overlay={"new.py": new, "old.py": ""})   # the PR moved it: old.py deleted
    assert not any("old.py" in b for _, b in pairs)
    _, pairs = dup_guard.matches(env, "new.py", env / "new.py", "", new, use_judge=False)
    assert any("old.py" in b for _, b in pairs)   # without the overlay, the stale row matches


def test_review_a_renamed_file_does_not_match_its_old_path(env: Path, tmp_path: Path, monkeypatch) -> None:
    import review
    git = ["git", "-C", str(env), "-c", "user.name=t", "-c", "user.email=t@t"]
    (env / "lib.py").write_text((env / "lib.py").read_text() + "\n\n" + ENUM + "\n\n" + ENUM.replace("badge", "tone"))
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "base"], check=True)
    ri.build()   # the index has lib.py
    subprocess.run(git[:3] + ["mv", "lib.py", "me.py"], check=True)
    (env / "me.py").write_text((env / "me.py").read_text() + "\n\n" + ME_A)   # and a function like lib.py's _me
    subprocess.run(git[:3] + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "rename"], check=True)
    sha = subprocess.run(git[:3] + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    subprocess.run(git[:3] + ["checkout", "-q", "HEAD^"], check=True)   # the checkout is behind the merge
    monkeypatch.setattr(review, "merged_prs", lambda root, after: [
        {"number": 9, "title": "rename", "mergeCommit": {"oid": sha}}])
    out = tmp_path / "review.md"
    assert review.run("1d", ["repo"], out, use_judge=False) == 0
    md = out.read_text()
    assert "1 new function(s) in 1 code file(s)" in md and "lib.py" not in md   # its old path is gone
