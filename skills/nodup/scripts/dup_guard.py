"""Claude Code hook: ask before writing code that duplicates existing code, with the reason.

    PreToolUse  (Write|Edit|MultiEdit): python3 -I <this> pre
    PostToolUse (Write|Edit|MultiEdit): python3 -I <this> post

`pre` reads the tool call on stdin and works out the file's text after the edit. It asks (an
approval prompt with the reason) when:
- a function the edit adds is alike a function elsewhere in your repos (reuse_index's rule); or
- the file is a recorded vendored copy of a shared unit (edit the master, then `vendor sync`).
Otherwise it stays silent and the write goes ahead. It never blocks outright, and any error in the
hook itself lets the write through, so a hook bug can't stop work.

With the judge on (repos.json "judge", default on), each match and near miss goes to ai_decide
(judge.py): a match it calls overlap/different isn't asked about (logged to judged-out.jsonl), a near
miss it calls duplicate is. When the judge can't answer, the rule's matches are asked about as before.

`post` records an approved duplicate in ~/.cache/reuse-first/approved.jsonl (for the review) and
re-indexes the written file, so the next check sees it.

In a repo that carries its own reuse guard (a PreToolUse hook in its committed .claude/settings.json), for a
file in that repo, `pre` stays silent and `post` only re-indexes (repo_guard): that repo's guard checks the edit,
for everyone who opens it. The exception is the shared repo_reuse_hook unit, which stands aside instead when
REUSE_FIRST_GLOBAL is set (your settings' env), so this hook keeps its check across repos there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "reuse" / "scripts"))   # the index (reuse)
import backlog  # noqa: E402
import judge  # noqa: E402
import meaning  # noqa: E402  (reuse: neighbours by what the code does)

MEANING = "by meaning"
import reuse_index as ri  # noqa: E402
import vendor  # noqa: E402

PENDING = ri.CACHE / "pending.json"
APPROVED = ri.CACHE / "approved.jsonl"
REMINDED = ri.CACHE / "reminded.json"  # files already reminded about, this session
JUDGED = ri.CACHE / "judged-out.jsonl"  # flagged pairs the judge dropped, for review
MAX_FUNCTIONS = 4  # added functions judged per edit (each up to 3 matches + 3 near misses)


def index_for(root: Path | None) -> dict[str, Any]:
    data = ri.load()
    if data is None:
        data = ri.build([root] if root else None)
    elif root and str(root) not in data.get("repos", {}):
        name = ri.remember_repo(root)  # any repo you edit in is indexed from now on (not a monorepo)
        if name is None:
            return data
        data["repos"][str(root)] = {"name": name, "indexed_at": ri.now(), "rows": ri.index_repo(name, root),
                                    **ri.checkout_meta(root)}   # its clone, so a worktree's copy isn't a match
        ri.CACHE.mkdir(parents=True, exist_ok=True)
        ri.INDEX.write_text(json.dumps(data))
    elif ri.age_hours(data) > 24:
        # Rebuild in the background; this check uses the day-old index.
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve().parents[2] / "reuse" / "scripts" / "reuse.py"),
                          "index"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    return data


_PREPARED: dict[tuple[str, str, int], tuple[dict[str, Any], list[ri.Row], dict[str, Any]]] = {}


def prepared(root: Path | None) -> tuple[dict[str, Any], list[ri.Row], dict[str, Any]]:
    """(index, its function rows, their idf table) for root, worked out once per index file version: the commit
    check and the review ask matches() for many files."""
    def key() -> tuple[str, str, int]:
        return str(root), str(ri.INDEX), ri.INDEX.stat().st_mtime_ns if ri.INDEX.exists() else 0
    k = key()
    if k not in _PREPARED:
        data = index_for(root)   # may add root to the index file
        rows = ri.all_rows(data)
        _PREPARED.clear()
        k = key()
        _PREPARED[k] = (data, rows, ri.idf_table(rows))
    return _PREPARED[k]


def approved_pairs() -> set[tuple[str, str]]:
    """(new function, existing repo:path:name) pairs already approved as a different job: not
    asked about again."""
    out: set[tuple[str, str]] = set()
    if APPROVED.exists():
        for line in APPROVED.read_text().splitlines():
            try:
                out |= {(a, b) for a, b in json.loads(line).get("pairs", [])}
            except ValueError:
                continue
    return out


REUSE_HOOK = ("reuse_hook", "dup_guard", "reuse-first", "reuse_first", "nodup")   # words in a repo's own reuse hook command
DEFERS, GLOBAL_ENV = "repo_reuse_hook", "REUSE_FIRST_GLOBAL"   # the shared repo hook, silent when the env var is set


def repo_guard(event: dict[str, Any], path: Path) -> str:
    """The session repo's own reuse hook, when it has one and the edited file is in that repo: '' otherwise.

    Claude Code runs the hooks of the repo the session started in (its committed .claude/settings.json) next to
    yours, so a repo that carries a reuse guard for everyone who opens it already checks this edit: this hook
    steps aside there, and each edit is checked once. Not when this script is that repo's own copy (it would step
    aside for itself), not for a file in another repo (the session repo's hook doesn't cover it), and not when the
    repo's hook is the shared repo_reuse_hook while REUSE_FIRST_GLOBAL is set: that one checks only its own repo,
    and stands aside for this one, which also compares with your other repos."""
    project = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ""
    root = ri.repo_root(Path(project)) if project else None
    if not root or not path.is_absolute() or not path.resolve().is_relative_to(root.resolve()):
        return ""
    if Path(__file__).resolve().is_relative_to(root.resolve()):
        return ""
    try:
        hooks = json.loads((root / ".claude/settings.json").read_text()).get("hooks") or {}
    except (OSError, ValueError, AttributeError):
        return ""
    for entry in hooks.get("PreToolUse") or []:
        for h in entry.get("hooks") or []:
            cmd = str(h.get("command") or "")
            if DEFERS in cmd and os.environ.get(GLOBAL_ENV):
                continue   # that repo's hook stands aside for this one (it covers all your repos)
            if any(w in cmd for w in REUSE_HOOK):
                return cmd
    return ""


def matches(root: Path | None, rel: str, path: Path, old: str, text: str, use_judge: bool = True,
            overlay: dict[str, str] | None = None) -> tuple[list[str], list[list[str]]]:
    """The functions a change (old -> text of rel) adds that are like existing code: (one line each for Claude, the
    [new, existing] pairs). The rule's matches the judge keeps, near misses it calls duplicate, neighbours by meaning
    whose top verdict is duplicate; the judge's drops are logged to judged-out.jsonl. The edit hook (pre), the
    commit check (seams' commit_check.py) and the review of merged PRs (review.py) ask this. A recorded vendored copy
    equal to its master is a copy on purpose (`vendor add`/`sync`), so nothing in it is a match; nor is the same
    file in another checkout of the clone (a worktree). use_judge=False: the rule's matches only (no judge, no
    neighbours by meaning). overlay: files of root's repo newer than the index (rel -> text, '' when deleted), such
    as a merged PR's files when the checkout is behind: their rows in the clone are replaced with these."""
    copy = vendor.copy_record(root, rel)
    master = vendor.master_path(copy) if copy else None
    if master and master.is_file() and vendor.digest(text) == vendor.digest(master.read_text(errors="replace")):
        return [], []
    added = ri.added_functions(old, text, rel)
    if not added:
        return [], []
    data, rows, idf = prepared(root)
    clone = ri.in_clone(data, root, rel)
    stale = {rel} | set(overlay or {})
    rows = [r for r in rows if not (r["path"] in stale and r["root"] in clone)]
    if overlay and root is not None:
        rows += [r for p, t in overlay.items() if t and p != rel
                 for r in ri.file_rows(ri.repo_name(root), root, p, t) if r.get("kind", "function") == "function"]
    ignore = approved_pairs()
    judging = use_judge and judge.config()["enabled"]
    skip = (str(root), rel)
    # Candidates: the rule's matches, plus near misses for the judge by meaning.
    cands: list[tuple[dict[str, Any], float, ri.Row, str, bool]] = []  # (fn, score, row, why, flagged)
    for f in added[:MAX_FUNCTIONS]:
        hits = ri.similar(f["name"], f["body"], rows, skip=skip, idf=idf, ignore=ignore)
        cands += [(f, s, r, why, True) for s, r, why in hits]
        if judging:
            flagged = {(r["root"], r["path"], r["name"]) for _, r, _ in hits}
            near = ri.near_misses(f["name"], f["body"], rows, skip=skip, idf=idf, ignore=ignore, exclude=flagged)
            cands += [(f, s, r, "", False) for s, r in near]
            if root is not None and f["body"].count("\n") >= 5:   # the same job written differently: by meaning
                seen = flagged | {(r["root"], r["path"], r["name"]) for _, r in near}
                src = "\n".join(text.splitlines()[f["line"] - 1:f["line"] - 1 + f["lines"]])   # as rows are embedded
                cands += [(f, s, r, MEANING, False) for s, r in
                          meaning.near(f["name"], src, rel, root, rows=rows, exclude=seen)]
    verdicts = judge.judge_many([(f["body"], judge.body_of(r)) for f, _, r, _, _ in cands]) \
        if judging else [None] * len(cands)
    lines, pairs, dropped = [], [], []
    for (f, score, r, why, flagged), v in zip(cands, verdicts):
        if flagged and not judge.keeps(v):
            dropped.append({"new": f["name"], "existing": f"{r['repo']}:{r['path']}:{r['name']}", "why": why,
                            "verdict": v})
            continue
        # a neighbour by meaning is kept as a flagged pair is (duplicate the top choice): an embedding found it, not
        # the shape of the code, so the judge's top choice decides (2026-11-29: fan-in's xxhash64 compare against
        # lfc_medallion.checksum.query judged duplicate 59%, its top choice; a checksum view judged different 2%)
        if not flagged and not ((v is not None and judge.keeps(v)) if why == MEANING else judge.promotes(v)):
            continue
        label = (f"{why}; judged {v['choice']} {v['duplicate']:.0%}" if flagged and v else why) if flagged \
            else (f"same job by meaning (code embeddings): judged {v['choice']} {v['duplicate']:.0%}" if why == MEANING
                  else f"same job by meaning: judged duplicate {v['duplicate']:.0%}")  # type: ignore[index]
        lines.append(f"- `{f['name']}` (new in {rel}) is {score:.0%} alike `{r['name']}` in "
                     f"{r['repo']}:{r['path']}:{r['line']} [{label}]" +
                     (f" ({r['doc']})" if r["doc"] else ""))
        pairs.append([f["name"], f"{r['repo']}:{r['path']}:{r['name']}"])
    if dropped:
        ri.CACHE.mkdir(parents=True, exist_ok=True)
        with JUDGED.open("a") as fh:
            for d in dropped:
                fh.write(json.dumps({"at": ri.now(), "file": str(path), **d}) + "\n")
    return lines, pairs


def pre(event: dict[str, Any]) -> None:
    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    path = Path(inp.get("file_path") or "")
    if tool not in ("Write", "Edit", "MultiEdit") or not path.name or not ri.is_code(path) and \
            path.suffix not in ri.CODE_EXT and not ri.is_skill(path):
        return
    if repo_guard(event, path):   # the repo's own guard checks this edit
        return
    root = ri.repo_root(path)
    rel = str(path.relative_to(root)) if root and path.is_relative_to(root) else str(path)
    copy = vendor.copy_record(root, rel) if root else None
    if copy:
        ri.ask(f"{rel} is a vendored copy of shared unit '{copy['unit']}'. Edit the master "
            f"({vendor.master_path(copy)}) and run `reuse.py vendor sync` in this repo, so every copy "
            f"stays the same. Approve only for a change that belongs in this repo alone; "
            f"`vendor status` will then show it as drift.")
        return
    if ri.is_skill(path):
        pre_skill(event, tool, inp, path, root, rel)
        return
    if ri.is_test(rel):
        return
    old = path.read_text(errors="replace") if path.exists() else ""
    text = ri.new_text(tool, inp, old)
    if not text:
        return
    lines, pairs = matches(root, rel, path, old, text)
    if not lines:
        return
    reason = ("This edit adds code that looks like existing code:\n" + "\n".join(lines[:6]) +
              "\nReuse or import it, extend it (a parameter, a field), or make it a shared unit "
              "(`reuse.py vendor`) if this repo needs its own copy. Approve only if the new code "
              "does a different job; say why.")
    ri.CACHE.mkdir(parents=True, exist_ok=True)
    pending = json.loads(PENDING.read_text()) if PENDING.exists() else {}
    pending[str(path)] = {"at": ri.now(), "reason": reason, "pairs": pairs,
                          "session": event.get("session_id")}
    PENDING.write_text(json.dumps(pending))
    ri.ask(reason)


def pre_skill(event: dict[str, Any], tool: str, inp: dict[str, Any], path: Path, root: Path | None,
              rel: str) -> None:
    """A new skill, or a new name or description: ask when an existing skill does the same job (or
    part of it), so the existing one is extended instead. Needs the judge: the word overlap alone
    is too weak for prose, so without an answer it stays silent."""
    old = path.read_text(errors="replace") if path.exists() else ""
    text = ri.new_text(tool, inp, old)
    new = ri.skill_of(text or "")
    if not new or (old and ri.skill_of(old) == new) or not judge.config()["enabled"]:
        return
    name, desc = new
    skills = ri.all_rows(index_for(root), "skill")
    ignore = approved_pairs()
    cands = [(sim, r) for sim, r in ri.similar_skills(name, desc, skills, skip=(str(root), rel) if root else None)
             if (name, f"{r['repo']}:{r['path']}:{r['name']}") not in ignore]
    verdicts = judge.judge_many([(f"{name}: {desc}", judge.skill_text(r)) for _, r in cands], kind="skill")
    lines, pairs = [], []
    for (_, r), v in zip(cands, verdicts):
        if not judge.skill_asks(v):
            continue
        lines.append(f"- skill `{name}` (in {rel}) and existing skill `{r['name']}` in {r['repo']}:{r['path']} "
                     f"[judged {v['choice']}: duplicate {v['duplicate']:.0%}, overlap {v['overlap']:.0%}]"  # type: ignore[index]
                     f" ({r['doc'][:140]})")
        pairs.append([name, f"{r['repo']}:{r['path']}:{r['name']}"])
    if not lines:
        return
    reason = ("This skill looks like one that already exists:\n" + "\n".join(lines) +
              "\nExtend the existing skill (a section, a script), make it a shared unit (`reuse.py vendor`) "
              "if this repo needs its own copy, or say how this one's job differs. Approve only if it's a "
              "different job; say why.")
    ri.CACHE.mkdir(parents=True, exist_ok=True)
    pending = json.loads(PENDING.read_text()) if PENDING.exists() else {}
    pending[str(path)] = {"at": ri.now(), "reason": reason, "pairs": pairs, "session": event.get("session_id")}
    PENDING.write_text(json.dumps(pending))
    ri.ask(reason)


def post(event: dict[str, Any]) -> None:
    inp = event.get("tool_input") or {}
    path = Path(inp.get("file_path") or "")
    if not path.name:
        return
    if PENDING.exists():
        pending = json.loads(PENDING.read_text())
        rec = pending.pop(str(path), None)
        if rec:
            with APPROVED.open("a") as f:
                f.write(json.dumps({"approved_at": ri.now(), "file": str(path), **rec}) + "\n")
            PENDING.write_text(json.dumps(pending))
    root = ri.repo_root(path) if path.exists() else None
    data = ri.load()
    if root and data and path.is_relative_to(root):
        ri.update_file(data, root, str(path.relative_to(root)))
    if root and path.is_relative_to(root) and not repo_guard(event, path):   # the index stays current either way
        remind(event, root, str(path.relative_to(root)))


def remind(event: dict[str, Any], root: Path, rel: str) -> None:
    """Known duplicate clusters of the file just edited (backlog.json): fix them with this change.
    Once per file per session, in any repo with a report (not one under repos.json "info_only")."""
    repo = ri.repo_name(root)
    found = backlog.reminders(repo, rel)
    if not found:
        return
    session = str(event.get("session_id") or "")
    seen = json.loads(REMINDED.read_text()) if REMINDED.exists() else {}
    done = set(seen.get(session, []))
    if rel in done:
        return
    seen = {session: sorted(done | {rel})}  # only this session's record is kept
    REMINDED.write_text(json.dumps(seen))
    lines = []
    for c in found[:5]:
        keep = c["keep"]
        others = [f"`{m['name']}` {m['path'] if m['repo'] == repo else m['repo'] + ':' + m['path']}:{m['line']}"
                  for m in c["members"] if m != keep]
        lines.append(f"- keep `{keep['name']}` ({keep['path'] if keep['repo'] == repo else keep['repo'] + ':' + keep['path']}"
                     f":{keep['line']}); copies: {', '.join(others[:6])}" + (" ..." if len(others) > 6 else ""))
    msg = (f"nodup backlog: {rel} has {len(found)} known duplicate cluster(s). If this change is in that "
           "code, fold the copies into the kept function as part of it (or tell the user they're there); "
           "don't start a separate sweep:\n" + "\n".join(lines))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}))


def main() -> int:
    try:
        event = json.load(sys.stdin)
        (pre if sys.argv[1:] == ["pre"] else post)(event)
    except Exception as e:  # noqa: BLE001 - never stop a write because the hook broke
        print(f"nodup hook skipped: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
