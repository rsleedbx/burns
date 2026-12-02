---
name: seams
description: >-
  Where code belongs, as code grows, the centre of reuse, nodup and blackbox: finds the concerns (an API, a
  CLI command, a host, a config file, a library operation) that several files reach on their own, functions
  that mix two concerns, scripts doing several jobs at top level, and concerns that call each other both
  ways; says which module owns each concern and which function to call, so code is refactored as functions
  are added instead of copied and tangled. A hook says so after an edit that spreads a concern. Before the
  code (seams.py --plan) and on existing code (seams.py <folders>). Use when the seams hook speaks, when
  adding a function to a module, when a change spans several files, when two scripts seem to do one job, when
  a file or function does two things, when asked where code should go or how to split a module, and before
  designing a module.
---

# Seams

Copies and tangled code start when a second or third file reaches the same thing on its own (a connection, a SQL
runner, a config file), or one function starts doing two jobs. Nobody knows the right structure at the start, so the
structure is checked as each function is added, and refactored then, while the change is small: each concern gets
one module the others call. This is the loop the other tools serve:

1. **Find** what exists (`reuse.py find`; a result in your repo says where its job lives).
2. **Add** the function: extend what exists, or write it where seams says the job belongs.
3. **Seams checks** the edit (the hook, below): if it spread a concern, it names the owner and the function to call.
4. **Refactor now**, in the same change: call the owner, or move the job into one module and call it from both.
5. **nodup** catches a copy that slipped through, and its report puts the kept copy where seams says the job belongs.

The scripts are the skill (standard library only, `python3 -I`). Run them; don't improvise.
`SE=~/.claude/skills/seams/scripts`. It reads the **reuse** skill's index. Overview: `~/.claude/skills/CODE-TOOLS.md`.

## Boxes by their inputs and outputs (before the concerns)

The concerns below say who reaches what. Above them, a design splits into boxes by what each step logically takes
in and gives out, black-box style. Before a design or a refactor across files, write each step as
`box: inputs -> outputs` and look for two shapes:

- **A chain:** one box's outputs are the next box's inputs. Cut there, and pass a file or plain data between them, not
  a live object: each box then runs, fails and is tested on its own, and a run can be replayed from the saved inputs.
  A box that needs an outside thing (a database login, a workspace) stays apart from a box that only computes.
- **A loop:** an output comes back as an input on a later round (what was observed, what a person chose). Keep the
  deciding box pure (inputs in, a plan out) and put whatever carries the plan out (restarts, drops, writes) in a box
  of its own, so the loop's decision can be tested from files and its effects can't hide in it.

- **A reuse boundary:** put the cut where another module could take the box and nothing more. A box's dependencies
  are what every consumer drags in, so it takes outside things as parameters (a session, a runner) and depends only on
  what its outputs need. Check it by naming a second consumer: introspect (database -> schema.yaml, stats.yaml) is
  used by routing and equally by data generation, which ingests nothing; it must not import a change source or
  silver to do it. A box that a second consumer can't take without unrelated modules is cut in the wrong place.

A function that both decides and does (measures, decides and changes tables in one call) is the mixed function of
this level: split it at the chain or the loop. Example (2026-11-26, FlowThrough routing): introspect (database ->
schema, stats), then change capture starts, then classify in a loop (schema, stats, observed log, decisions -> plan),
then the layers that carry the plan out. The pieces existed in five modules passing Python objects; the boxes put
files between them.

### Contracts and the glossary (`iograph.py`)

Write the box down before the code, per function, in a `contracts.txt` beside it, one line each:
`module.function: what it does in one sentence | inputs -> outputs` (a dotted module found under the file's folder,
or `path/to.py:function`; `-` for a helper with no repo data; `[x]` an outside read or write). The nouns come from
`glossary.txt` at the repo root, one meaning per word: `term: meaning (generic) (not: other, words)`. `(generic)`
marks a noun every reader takes (a session, a connection), which links nothing; `(not: ...)` the words not to use
for it (a connection type isn't an `engine`).

`python3 -I $SE/iograph.py <repo>` reads them and reports: nouns no term names; who makes and who takes each noun,
a **seam** being one noun made in 2+ modules from the same input or outside read (made from different inputs, it's one
format with several makers; a maker that calls another maker, a wrapper, isn't counted); functions clustered by the
nouns they share; parameters named with a word the glossary rules out for that input; public functions with no
contract in a contracted module. The hook adds the last two after an edit. Tried 2026-11-29 on the tests repo's
lfc-source-catalog, lfc-source-sizing and lfc-medallion (36 contracts, 35 terms): it found size.py's own copy of the
size query's fallback (the same `size rows` from `[source]`, without the other engines' catalog fallback) and
`table_plan(engine=)` taking a connection type; neither the concerns nor nodup had.

## When the hook speaks

`seams_hook.py` runs after every Write, Edit or MultiEdit (PostToolUse, in your settings). For a code file in a git
checkout, it compares the file with its last commit (nothing, for a new file) against the rest of the checkout, and
tells Claude when the change made a function reach something that **2 or more other files** already reach on their
own, and this file didn't before:

> seams: this edit changes where code belongs.
> - `lakebase` in governance/zz_conn.py reaches lib:databricks.postgres, lib:psycopg.connect on its own, like 3 other
>   files (app/app.py, evidence/collect.py, governance/lakebase_grants.py). Most of it is in app/app.py (pg): call
>   that, or move it into one module now and call it from both.

Do the move in the same change: call the named function, or, when the owner is an app or script others shouldn't
import, move the job into a shared module and make both call it. If the job really differs, say why in one line and
go on. Each finding is said once per session; it never blocks; a checkout of more than 5,000 code files is skipped;
`SEAMS_HOOK_OFF=1` turns it off. The owner is a file with functions that do only this job (a helper to call), then a
shared-sounding module (shared, common, lib, util, client), then the one doing it most.


**At commit time.** `commit_check.py` (PreToolUse, Bash) runs before a `git commit`: for each code file the commit can
hold (changed against HEAD, or `git add`ed by the command), the same spread check, the contracts notes and nodup's
check (`dup_guard.matches`), with the file's HEAD text as before. A file a script, sed or heredoc changed never passed
the edit hooks; this is where it is checked. New findings refuse the commit once, with the move to make; the retry
goes through. Findings already said this session (after an edit) stay quiet.

## The report

- **Before the code:** write the planned functions as `name: need, need` lines (what each must know: the workspace
  API, a config file, an outside service, another function) and run `python3 -I $SE/seams.py --plan <file>`.
- **On existing code:** `python3 -I $SE/seams.py <folders or files>... --out /tmp/seams.md` (folders are read as git
  lists them; each file's rows are cached by content in `~/.cache/seams/`, so a second run is fast).

Read it in this order:
1. **Concerns spread over files:** an API, command, host, file or library operation several files reach on their
   own. That's where copies live: give it one module the others call.
2. **Mixed functions:** a function touching two or more groups does two jobs. Split it, or keep it as the one place
   that composes them (it calls into each group and holds nothing of their own).
3. **Scripts that reach several concerns at top level:** once a concern has a module, call it from there.
4. **Shared modules:** called from several files, as intended; nothing to do.
5. **Calls between groups:** keep them one way, from specific to generic; a cycle means a boundary is wrong.

Dependencies point to the generic side: a module that takes its outside thing as a parameter (a workspace, a client)
knows nothing of its callers.

## The other tools ask seams

- **nodup report:** the copy to keep is the one in the file seams says owns what the copies touch; when none is
  there, the cluster says which function to call instead. Its **Structure (seams)** section counts spread concerns,
  mixed functions, scripts and cycles, with the change since the last report (`reports/<repo>.seams.jsonl`).
- **reuse find:** a function in the repo you're in carries `seams: owns X` or `seams: X is mostly in F (fns)`.
- **blackbox show:** the repo's page ends with **Where code belongs (seams)**: the biggest spread concerns and owners.

## What it reads

- **A concern is a job, not a whole library:** a call is named by the operation used (`lib:psycopg.connect`,
  `lib:databricks.postgres`, `api:/api/2.0/sql`), also through a module-level client (`w = WorkspaceClient()`, then
  `w.postgres...`). Making the client is setup; two operations always used together are one concern.
- **Code outside functions** is one row per file (`(module level)`).
- **A library function imported by name** is its operation too (`from psycopg import connect` -> `lib:psycopg.connect`).
- **Not concerns:** a file's flags, numbers and type aliases; names imported from the scanned code's own modules
  (they stand for that module); calling two shared modules (composing); a whole library, or a capitalised name in it
  (a type, an error, a constant, a client being made: `Column`, `TransportError`, `SUCCEEDED`, `AsyncClient`);
  platform basics every notebook or app uses (`spark`, `dlt`, `dbutils.widgets`, `dbutils.jobs`, `streamlit`, `pandas`,
  a YAML or TOML reader) and the vocabulary an app is written in (`sqlalchemy` but making an engine, `pydantic`,
  `alembic`, `fastapi`, `starlette`, `anyio`, `lxml`, `bs4`, `mlflow` tracing spans); code that looks like a file or
  host (`spark.sql.shuffle`, `response.json()`, `https://full-url`); a file, URL or command named only
  in a docstring or a message (an exception, `print`, a logger, `help=`); scratch file names (`st.json`); this
  machine (`localhost`, `127.0.0.1`); vendored copies (`.vendored.json`: the master is where they live).

## Measured (2026-11-20, each finding checked by hand)

| Code | Before the fixes | After |
|---|---|---|
| a Databricks app (Lakebase, Genie, serving) | 0 findings (missed all three) | 3 spread, all real: the Lakebase connection built in 3 files, the app and user lookups in 3, Genie and serving in 2 |
| reuse, nodup, seams scripts | 2 spread (1 false), 20 mixed (mostly a file's own constants) | 1 spread, real (`approved.jsonl` spelled in two files), 2 mixed |
| two packages of a tools repo | 13 spread, 80 mixed | 8 spread (about 6 real), 5 mixed |
| all of that tools repo (3,123 functions) | over 300 s (it read untracked virtualenvs) | 6.5 s cold, 0.5 s warm |
| a web app with its scripts and notebooks (about 11,000 functions; 2026-11-21) | 124 spread (mostly framework words and type names), 380 mixed, 1,159 cycles | 40 spread (about 14 real: one database connection built in 8 scripts and 5 notebooks beside the app's own connection module, engines made in 9 files, two clients for one issue tracker, sign-in code, the policy readers; about 13 plausible; about 13 weak, mostly a server and its client naming one route), 13 mixed, 1 cycle; 31 s cold |

**The nudge, replayed over history** (`replay.py run <repo>` writes each past commit's files in order onto its parent,
as a session would, and records what the hook would have said; `replay.py score` reads it):

| Repo | Edits adding a function | Spoke on, at 1 / 2 / 3 other files | Notes at 2, judged by hand |
|---|---|---|---|
| a tests repo (183 commits; tuned here) | 226 | 10% / 2% / 1% (was 12% / 4% / 2% before the 2026-11-21 vocabulary rules) | 5 of 5 worth saying (`schema.yaml` read in a fourth file, a third `psycopg.connect`); the 5 dropped were about `sqlglot` node classes and `psycopg.SQL` |
| a tools repo (285 commits; commits 124 to 285 held out from tuning) | 363 | 20% / 11% / 7% | held out: 40 notes, about 25 right (four new SQL runners pointed at `shared.py`'s `test_source`; readers of four YAML registries pointed at their loaders), about 10 plausible, about 5 weak |

The 2-file threshold is the default (`MIN_OTHER_FILES`). Recall on nodup's known copies is a different question: most
copies in that repo are the same few functions in one file per database engine, which touch nothing outside (nodup's
kind, caught by its hook as they're written), and the nudge flagged none of them; its job is the concern several files
reach on their own.

## Limits

- Python by its AST; shell and JS only by the commands, hosts and files they spell (coarser). A shell line that runs
  Python counts as reaching it: `python3 .../model-sql.py` is `mod:model-sql`, `python -m pkg.mod` is `lib:pkg`, so
  a script's seams to its Python helpers (what a port to Python turns into imports) show as groups.
- A CLI counts as one concern (`cmd:databricks`), whatever the subcommand: good for "several files shell out on their
  own", too coarse to say which function to call; nodup's report doesn't place a cluster on a bare CLI name.
- A Unity Catalog call made through the `databricks` CLI counts as two concerns (the CLI and the API path).
- The platform-basics list is fixed in the script (`PLATFORM_OPS`); a framework missing from it shows up as spread.
- Cycles are in the report, not the nudge (group numbers aren't stable from one edit to the next).
  A cycle counts only between groups that hold an outside job, not between two shared modules' callers.
- A route the app serves and the client that calls it both name the path (`api:/api/v1`): seen as spread; weak.
- A library's own classes are types, not jobs: three files building the same `sqlglot` nodes (`exp.DataType`,
  `ColumnDef`) aren't seen (tried 2026-11-21: counting called classes brought `WorkspaceClient()` setup back as noise
  and didn't recover them). Copies of that kind are nodup's.
- The tools repo's replay numbers above predate the 2026-11-21 rules; not rerun.
