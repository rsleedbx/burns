# Code tools: seams, reuse, nodup, blackbox

Four tools for clean, modular, compact code with no copies, and for knowing what existing code does. **Seams is the
centre:** nobody knows the right structure at the start, so the structure is checked as each function is added and
refactored then, while the change is small. Copies and tangles start when a second or third file reaches the same
thing on its own (a connection, a SQL runner, a config file), or one function starts doing two jobs; seams is the one
that sees that, and the other three feed it. How to run each and read its output: [seams](seams/SKILL.md),
[reuse](reuse/SKILL.md), [nodup](nodup/SKILL.md), [blackbox](blackbox/SKILL.md).

## The loop

1. **Find** what exists before writing (`reuse.py find`). A result in your repo says where its job lives (seams).
2. **Add** the function: extend what exists, or write it where seams says the job belongs.
3. **Seams checks** the edit: its hook tells Claude when the edit made a file reach what 2+ other files already reach
   on their own, naming the file and function that own it.
4. **Refactor now**, in the same change: call the owner, or move the job into one module and call it from both.
5. **nodup** asks before a copy is written, and its report keeps the copy where seams says the job belongs, with the
   structure's trend report over report.
6. **blackbox** maps a repo you didn't write (and yours), and its page ends with seams' view of where code belongs.

| | Job | Runs | Main command |
|---|---|---|---|
| **seams** | Where code belongs as it grows: concerns several files reach on their own, which module owns each, what to split; boxes by their inputs and outputs from contracts.txt and glossary.txt | Its hook after every Write, Edit or MultiEdit, and before a `git commit` (`commit_check.py`); on request before a design | `seams.py <folders>`, `seams.py --plan <file>`, `iograph.py <repo>`; `replay.py` to tune |
| **reuse** | Find what already does a job; shared copies of one master; a repo's toolbox (one default tool per job) | Claude runs `find` before writing a function | `reuse.py find <words>`, `reuse.py vendor`, `reuse.py toolbox` |
| **nodup** | Asks before an edit adds a function like an existing one, or edits a vendored copy; the duplicate backlog; the daily review of merged PRs | Its hook before and after every Write, Edit or MultiEdit; before a `git commit` through seams' `commit_check.py`; `review` once a day | the hook; `nodup.py report`, `dups`, `approved`, `review` |
| **blackbox** | Map what code does and who uses what: REST calls, callers, schedules, versions, snapshots compared | When asked, or before working in a repo you didn't write | `blackbox.py build`, `show`, `callers`, `trace`, `who-reads` |

All read reuse's index (`reuse_index.py`, a shared unit) or its repo lists; calls between them go one way: the
commands compose (`reuse.py`, `nodup.py`, `blackbox.py` ask seams), the index and seams know nothing of their callers.

## Tools they use, and without them

| Tool | Used by | For | Without it |
|---|---|---|---|
| Python `ast` (stdlib) | all four | Python functions, calls, imports, constants, docstrings; seams' concerns | always there |
| [ast-grep](https://ast-grep.github.io) (tree-sitter) | reuse, nodup, seams, blackbox | Shell and JS/TS functions; REST call sites and served routes | reuse: a brace-matching scan (a few functions run long); blackbox `build` needs it (the REST facts) |
| Token and effect similarity (`reuse_index.py`) | nodup, reuse | "Alike": rare body tokens (IDF-weighted) and shared commands, calls, API paths | the core; no outside dependency |
| Databricks embeddings (`meaning.py`, `databricks-gte-large-en` via `databricks api post`; vectors in `~/.cache/reuse-first/meaning.sqlite`) | reuse `near`, nodup's hook | The same job written differently: the 10 nearest functions by code embeddings, sent to the judge | `near` says nothing; the hook skips it |
| Databricks `ai_decide` (`judge.py`, via `databricks api post`, so no token is handled) | nodup, `report`, `dups --judge` | A judge by meaning: duplicate, overlap or different, to drop false alarms and catch copies in other words | signed out, timeout or Beta off: the similarity rule decides alone |
| [jscpd](https://github.com/kucherenko/jscpd) (Node, via `npx`) | `nodup.py report` | Copied blocks: text repeated as is, inside functions, YAML, Markdown, shell; `--with` across repos | the report says so and asks before installing Node |
| git (`ls-files`, worktrees, `grep -F`, history) | all four | Which files count; one entry per clone with its worktrees; `who-reads` text search; seams' last-commit baseline and replay | required |
| [CodeGraph](https://github.com/colbymchenry/codegraph) 1.6.2 (tree-sitter + SQLite, npm, pinned) | blackbox | The call graph at a git ref, a snapshot per commit | `callers` and `trace` fall back to `who-reads`, and say so |
| An I/O index (repos.json `io_index`: a command that prints parsed facts) | blackbox `who-reads` | Reads, writes, runs and calls with where each runs, for the files in its scope | text matches only |

## Where the data lives

| Path | What |
|---|---|
| `~/.claude/reuse-first/repos.json` | Repos to index, `info_only`, ignore globs, thresholds, judge and meaning profiles, `io_index`, `blackbox` naming, `review` repos, `toolbox` paths |
| `~/.claude/reuse-first/seen-repos.json`, `big-repos.json` | Repos you edited in (indexed too); ones too big to index |
| `~/.claude/reuse-first/shared/` | Masters of the shared units, listed in `registry.json`; a repo's copies are in its `.vendored.json` |
| `~/.claude/reuse-first/reports/<repo>.md`, `<repo>.seams.jsonl`, `review-<date>.md` | nodup's report per repo; seams' structure numbers, one line per report (the trend); the daily review |
| `toolbox.yaml` / `toolbox.json` in a repo (root or `.claude/`) | The repo's default tool per job (reuse's `toolbox.py`) |
| `~/.cache/reuse-first/` | `index.json`, `judge.json` (verdicts), `pending.json`, `approved.jsonl`, `judged-out.jsonl`, `reminded.json` |
| `~/.cache/seams/` | `rows.json` (each file's seams rows, by content), `told.json` (what the hook said this session) |
| `~/.claude/blackbox/repos.json` | Repos with build settings (sparse paths, ref, versions); others take defaults |
| `~/.cache/blackbox/<repo>/<commit>/` | A snapshot: `codegraph.db` and the facts; `worktrees/` holds the sparse checkouts |
| `~/.local/codegraph/` | The pinned CodeGraph install |

## The hooks

| Where | Hook | Covers | When it stays silent |
|---|---|---|---|
| `~/.claude/settings.json` (yours), PostToolUse | `seams_hook.py` | Every git checkout you edit in, against the rest of it | Nothing spread (the usual case); a finding already said this session; a checkout over 5,000 code files; `SEAMS_HOOK_OFF=1` |
| `~/.claude/settings.json` (yours), PreToolUse Bash | `commit_check.py` (seams) | Before a `git commit`: the files it can hold (changed against HEAD, and new ones the command `git add`s), with seams', iograph's and nodup's checks (`dup_guard.matches`); a file changed by a script, sed or a heredoc was never seen by the edit hooks | Not a commit; no code file in it; over 40 changed files; a finding already said this session (after an edit or an earlier try); refuses once, then the retry goes through |
| `~/.claude/settings.json` (yours), Pre/PostToolUse | `dup_guard.py pre` / `post` (nodup) | Every repo you edit in, compared with all your repos | In a repo whose committed `.claude/settings.json` has its own reuse hook, except `repo_reuse_hook` |
| A repo's `.claude/settings.json` | `bin/repo_reuse_hook` (a vendored copy) | That repo only, for anyone who opens it; nothing sent | `REUSE_FIRST_GLOBAL=1` (set in your env), so yours runs there instead |

nodup asks before a write (a copy is about to land); seams tells after it (the structure changed). Neither blocks on
its own errors: any hook error lets the edit through.

## One run of each (2026-11-20)

- **seams:** a new `lakebase()` helper in `governance/`: "reaches lib:databricks.postgres, lib:psycopg.connect on its
  own, like 3 other files ... Most of it is in app/app.py (pg): call that" (0.44 s). Replayed over the tests repo's
  183 commits it spoke on 5% of the edits adding a function, 12 of 13 notes worth saying.
- **nodup:** a copy of a `sql()` helper offered as a new file, in three repos. Each time it asked, naming
  an existing `sql` in a tools repo (both run `/api/2.0/sql/statements`; judged duplicate 98%). That repo's report
  keeps the SQL runners' copy in its shared library module, where seams says that job lives.
- **reuse:** `find run sql statement warehouse` in that repo shows the helper with `seams: api:/api/2.0/sql is
  mostly in <its shared module> (test_source)`.
- **blackbox:** `callers <app repo> sql` on a Databricks app listed `module level of evidence/collect.py: lines 60 (src = ...), 61,
  ...` (all 12 calls); `show <app repo>` ends with the three concerns seams finds spread and their owners.

## Not covered

- Languages other than Python, shell and JS/TS aren't indexed; SQL files are for `find` only, not compared.
- nodup checks only functions an edit adds by name, not a changed existing function.
- A copy that shares no words, name or effects with the original slips past nodup; `find` before writing catches it.
- seams sees concerns by what code reaches (APIs, commands, files, operations); a copy that reaches nothing outside
  (the same small function in one file per engine) is nodup's to catch.
