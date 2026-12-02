---
name: nodup
description: >-
  No duplicate code. A hook asks before an edit adds a function like one in any of your repos (the same rare
  tokens, the same command or API path, or the same job judged by meaning with Databricks ai_decide), or
  edits a vendored copy; this skill says what to do when it asks. Also each repo's duplicate backlog
  (nodup.py report: judged clusters and which copy to keep, blocks copied as is through jscpd, across repos
  with --with), approved duplicates, and skills that repeat each other. Use when the hook asks, when asked
  whether code is copied somewhere, to clean up a repo's duplicates, or to check a new skill against others.
---

# nodup

The duplicate hook (`dup_guard.py`, before and after every Write, Edit or MultiEdit) and the duplicate backlog.
It reads the **reuse** skill's index (`~/.claude/skills/reuse`); where the one copy should live is a **seams**
question (`~/.claude/skills/seams`). Overview: `~/.claude/skills/CODE-TOOLS.md`.

The scripts are the skill (standard library only, `python3 -I`). Run them; don't improvise.
`R=~/.claude/skills/reuse/scripts` (find, vendor), `N=~/.claude/skills/nodup/scripts` (duplicates), `SE=~/.claude/skills/seams/scripts` (structure).

## When the hook asks

**A repo with its own guard.** A repo others use carries its reuse guard itself: a PreToolUse hook in its
committed `.claude/settings.json`, the skill in its `.claude/skills/`. Claude Code runs that next to this
hook, so in a session started in such a repo, for a file in that repo, this hook stays silent and the repo's
guard checks the edit (each edit checked once). A file in another repo is still checked here.

For a repo with no guard of its own (a public one), give it the shared one: `vendor add reuse_index --dest
bin/repo_reuse_hook` and `vendor add repo_reuse_hook --dest bin/repo_reuse_hook`, then a PreToolUse hook (matcher
`Write|Edit|MultiEdit`) in its committed `.claude/settings.json`:
`f="$CLAUDE_PROJECT_DIR/bin/repo_reuse_hook/scripts/repo_reuse_hook.py"; [ ! -f "$f" ] || python3 -I "$f"`.
It compares an edit only with that repo's own functions (no judge, nothing sent) and asks once per function per
session. It works the other way round: with `REUSE_FIRST_GLOBAL=1` in your settings' `env` it is the one that stays
silent, so this hook keeps its check across all your repos there (copies from an internal repo included).

The PreToolUse hook (`dup_guard.py pre`) compares each function a Write or Edit adds with the index
and asks, with the matches and why they matched:
- `[body]`: rare tokens mostly the same (IDF-weighted);
- `[both run <cmd>]`: both run the same distinctive command or API path, in different words (at any
  length: a 4-line wrapper of the same command counts; a command named only in a docstring doesn't);
- `[does the same: ...]`: the same calls and named strings;
- `[same name]` / `[body, short]`: the same name and a similar body / a near-identical short function.

- `[...; judged duplicate N%]` / `[same job by meaning: judged duplicate N%]`: the judge (below)
  confirmed a match, or found one the rule missed.

Tell the user which existing function it matches and the better move (import, extend, or a shared
unit). If they approve, the pair is recorded in `~/.cache/reuse-first/approved.jsonl` and isn't
asked about again; `nodup.py approved` lists them with their reasons. Editing a vendored copy
also asks: edit the master and `vendor sync` instead, unless the change belongs in that repo alone.

A match that does the same job differently (another escaping, another default) is a lead, not a
bug: its docstring is a claim. Before testing, read what the code already produced where it ran (the
stored comment, the table, the run output) on its own workspace; test only when that can't settle it.
Example (2026-11-18): a helper that doubles `'` for `COMMENT ON ... IS '...'` looked wrong beside
`spark_string` (backslash; its doc says `''` isn't a quote). The stored comments on e2fieldeng kept
their apostrophes: `''` works in `COMMENT`, while `SELECT 'a''b'` gives `ab` (DBSQL 4.2.0).

## Skills

Every `SKILL.md` is indexed by its name and description (apart from functions, never compared as
code). Writing a new skill, or changing a skill's name or description, makes the hook compare it
with the closest existing skills (up to 4), and the judge decides with a skill question: duplicate,
overlap (one should extend or use the other) or different. It asks when duplicate plus overlap
reach 60%, naming the existing skill. Without a judge answer it stays silent: word overlap alone is
too weak for prose. `nodup.py skills [--repo <name>]` lists the skill pairs judged the same job
or part of it; the list is saved as `~/.claude/reuse-first/reports/skills.txt`.

## The backlog (reports, fixed as you go)

```bash
python3 -I $N/nodup.py report --repo <name> [--root <checkout>] [--source "<repo> origin/main at <sha>"]
                                 [--with <folder of another repo>]...
```
(`--repo` defaults to the current directory's repo) writes `~/.claude/reuse-first/reports/<repo>.md`: the judged duplicates grouped into
clusters, in five parts by what they are: functions of 6 or more lines (the backlog to fold; the headline counts
these), small functions, constants spelled in several files, SQL/YAML/Markdown sections, and database migrations
(all copies in a `migrations/versions` or `alembic/versions` folder: frozen once run, listed but never reminded
about). In each part, biggest first, each with a copy to keep: the one in the file **seams** says owns what the copies touch
(`where it belongs (seams)`; when no copy is there, it names the function to call instead), else one in a shared/lib
folder, then one with a doc line, then the shortest path (if none is in a shared module, the report says to move it
into one). The report ends with **Structure (seams)**: concerns spread over files, mixed functions, scripts doing
several jobs at top level and cycles, with the change since the last report (`reports/<repo>.seams.jsonl`).
A function in several worktrees of one clone is one member, marked `(also on <branch>)`. When the kept
copy is in another repo, the report says to make it a shared unit and take a copy (`vendor register`,
`vendor add`): a repo can't import another repo's code. It also saves `~/.cache/reuse-first/backlog.json`. For a checkout on an old branch, build from a temporary
`git worktree add --detach <dir> origin/main` and pass it as `--root`, then remove the worktree.

Fix as you go, not in one sweep: after an edit to a file in a cluster (not a migration), in any repo with a report,
the PostToolUse hook names the cluster to Claude once per file
per session. Fold the copies into the kept one when the change is in that code; otherwise mention them.
Repos under `info_only` (ones that aren't yours) get the report and no reminders.
`dups [--repo <name>] [--judge]` prints the pairs for a quick look.

The report ends with **Copied blocks (jscpd)**: runs of text repeated as is, also inside functions and in YAML,
Markdown and shell, which the function index doesn't see (`--no-jscpd` leaves it out). It needs Node. If the report
says Node isn't installed, ask the user before installing it (the report names the command) and install nothing
without a yes; in a terminal the report asks itself. Generated files go in `jscpd_ignore` in `repos.json`.

`--with <folder>` (repeatable) adds **Copied from other repos**: only the blocks shared between this repo and
that folder of another repo (a package it uses, a skill it copied from), not each side's own repeats. Give
the folders the repo draws on (`--with <other repo>/skills/<skill>`): a whole large repo is slow.
Measured 2026-11-20: a vendored `chrome_session.py` and its master, 219 lines found. jscpd quirks handled
here: it names outside files relative to where it runs (`../..`), reads only one of `.` and an absolute
path, and its `.gitignore` reader drops a tree ignored by `*` with `!dir/**` exceptions (all of
`~/.claude`), so `--with` runs pass absolute paths and `--no-gitignore`.

## The daily review (merged PRs)

```bash
python3 -I $N/nodup.py review [--since 1d] [--repo <name>]... [--no-judge] [--out <md>]
```

For the PRs merged in the window (`gh`, in each repo's checkout; repos: `--repo`, else repos.json `"review"`,
else every listed repo with a GitHub remote), each code file a PR changed is checked as the edit hook checks an
edit (`dup_guard.matches`: the rule, the judge, neighbours by meaning), tests and the copies the merge records in
`.vendored.json` left out, and the same file in another worktree of the clone isn't a match. Then the known
duplicate clusters of the touched files (from `report`'s backlog) and the second ways of each toolbox job (the
reuse skill's toolbox). Written to `~/.claude/reuse-first/reports/review-<date>.md` and printed; exit 1 when a
repo's PRs couldn't be listed or a merge commit isn't fetched, so a failure never reads as "nothing found".
Measured 2026-12-02 on three repos, two days (20 PRs): 2 min with `--no-judge` (about 1.5 s per new function, as
the hook), 13 min with the judge.

For each finding decide: fold into one (a follow-up PR), keep (say why: a public script stays self-contained), or
change the toolbox.

## The judge by meaning (ai_decide)

`judge.py` asks Databricks `ai_decide` (REST `POST /api/2.0/ai-functions/ai-decide`, through
`databricks api post --profile <p>`, so the CLI signs in and no token is handled) one choice question
about each candidate pair: duplicate, overlap (one is a step of the other) or different.
- A rule match judged overlap/different isn't asked about; it's logged to
  `~/.cache/reuse-first/judged-out.jsonl` so the judge can be checked.
- A near miss (tokens 30%+, the same name, or 2+ shared effects) judged duplicate at 70%+ is asked about.
- **By meaning:** for a new function of 6+ lines, the 10 functions of its repo nearest by code embeddings (reuse's
  `meaning.py`, outside its own file, not already a candidate) go to the judge too, and one judged duplicate (its top
  choice) is asked about, labelled `[same job by meaning (code embeddings): judged ...]`. These are copies that share
  no words, name or effect: tried 2026-11-29, a new row fingerprint over sha2/concat_ws in one skill was asked about
  against another skill's `checksum.query` (judged duplicate, 39%, its top choice), and a checksum *view* nearby was
  judged different (2%). No judge answer: not shown. The repo's vectors not filled yet: skipped, and filled in the
  background (`meaning.py fill`).
- No answer (signed out, timeout, Beta off): the rule decides alone, as without the judge.

Profiles: Databricks CLI profiles, tried in order (repos.json `"judge": {"profiles": [...]}`; no default: with
none set the judge is off and the rule decides alone; `"enabled": false` turns it off; `"path"` overrides the API
path). A failing profile is skipped for 10 minutes. Verdicts are cached in
`judge.json`; a hook check takes ~1.4 s cold, ~0.4 s cached. `dups --judge` sorts the backlog the same way.

Measured 2026-11-18: 9 labelled pairs (three duplicates a tools repo had removed, look-alikes, and
status badges over different statuses) split cleanly (duplicates 0.63 to 0.99, the rest 0.02 to 0.20). In the hook test it dropped two false
alarms and found two real copies the rule missed (both call `current-user me` through their own
helper). On one repo's backlog it called 10 of 51 flagged pairs overlap or different.

## Limits

- Module constants aren't compared: the index keeps upper-case constants for `find` only. A rule written as a constant
  in two files (`DIMENSION_ROLES = ("dimension", "lookup", "bridge")` in two packages, 2026-11-22) passes the hook;
  `reuse find` on the rule's words before writing it is what finds the first.

- Skills are compared only when the judge answers.
- Without the judge, similarity is by tokens and effects, not meaning. With it, near misses and the 10 nearest by
  meaning are judged; a copy ranked lower by the embeddings still slips through (on the tests repo before step 3,
  2026-11-29: the three copies written differently ranked 3rd to 18th of 2,484; one of the three, a second catalog
  reader, wasn't in the 10 nearest). ai_decide is a Beta: expect its answers to shift.
- Only functions an edit adds by name are checked; a changed existing function isn't.
