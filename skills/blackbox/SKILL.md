---
name: blackbox
description: >-
  Map what code does and who uses what, in any repo (yours or someone else's): every box's inputs
  (tables, files and APIs it reads), outputs, controls (documented and not), limits, external REST
  calls, call graph and schedules, at any zoom (two systems and how they interact; one system's
  parts; one part's internals). Built from the code at a git ref, keyed by version and commit, so
  snapshots compare. Use when asking "who calls this REST API", "who reads or writes this file,
  table or tag", "what feeds this job", "what does version 2 change", or tracing a call up to its
  entry point. Without a build: who-reads, every site that reads, writes or names a file, key or
  tag. Pairs with reuse and seams: map first, then search and place code before writing.
---

# Blackbox analysis

Treat a system as boxes. Each box has the same seven faces:

| Face | What it lists | From |
|---|---|---|
| Inputs | Tables and files it reads, APIs it reads from, messages it receives | Code (SQL `FROM`, `spark.table`, REST calls), job definitions |
| Outputs | Tables it writes, APIs it writes to, what it serves | Code (`INSERT`, `MERGE`, `saveAsTable`), served routes |
| Controls | Flags, kill switches, job parameters, env vars, config tables; marked documented when a doc names them | Code, bundle YAML, docs |
| Limits | Caps, batch sizes, timeouts, windows, retries, retention | Code constants and parameters |
| External calls | REST and SDK calls out of the box | ast-grep over the code (built) |
| Graph | Who calls what inside the box, and the edges to other boxes | CodeGraph (built) |
| Schedules | Jobs, crons, triggers, and what each runs | Bundle YAML per target |

A box can be zoomed. The top level is systems (an app and the platform it runs on) and the edges between them.
One level down, one system's parts (the app's Gmail, Drive and Calendar sync, its bundle, its memory service). One
more, a part's jobs
and modules. The faces are the same at every level: a parent's faces are its children's faces minus
what flows between them.

The scripts are the skill. Run them; don't improvise the parse. When a run fails on a case they don't
handle, fix the script, add a test, and record the case here.

## Run

`scripts/blackbox.py`, run with `python3 -I` (PyYAML for bundles):

```bash
B="python3 -I $HOME/.claude/skills/blackbox/scripts/blackbox.py"
$B --install                                   # CodeGraph 1.6.2 (npm, pinned, telemetry off), once
$B build app [--ref origin/main] [--fetch]     # snapshot the repo at the ref, every face
$B show app                                    # the discovered boxes and the links between them, then
                                               # where code belongs (seams): spread concerns and their owners
$B show app google-workspace                   # zoom: the boxes inside it, then its faces
$B show app google-workspace/gmail --out x.md  # deeper; --out writes the Markdown (Mermaid diagrams)
$B show app --unit gmail_fetch_workflow        # one job's faces
$B show platform+app --out x.md                # several systems and how they interact
$B show platform+app platform                  # zoom into one system: which of its boxes talk to which
$B rest app --family gmail --kind call         # REST calls out (also --kind serves, literal)
$B trace app messages.get                      # a call up through its callers to the entry points
$B callers app fetch --depth 3                 # each caller chain, the call's line by its caller;
                                               # calls outside any function: "module level of <file>: lines ..."
$B diff app <commit-a> <commit-b>              # REST sites added and removed between snapshots
$B snapshots app
$B history app --since 2026-11-13 [--every day|commit] [--max 30]   # snapshots over a range
$B changes app --since 2026-11-13 --out x.md   # what changed at each snapshot, with the commit
$B when app job:nightly_cleanup               # the commit where a fact changed (bisects)
$B when app max_retries                        # a name: every fact it names (limit:, control:)
$B who-reads _plan.yaml [--in <folder>]...     # no build: every site that reads, writes or names it
$B who-reads --in <folder> -- "-- name:"       # text that starts with -: options first, then --
```

## Without a build: who-reads

The fallback when blackbox can't run: a repo never built, or no CodeGraph.
`callers` and `trace` on a repo with no snapshot fall back to it by themselves (the folder from `repos.json`,
the argument as a folder, or the current repo), and say so. `scripts/who_reads.py` greps the working tree
(`git grep -F`, untracked files too) and puts each site in a group, with the function around it
(the reuse skill's `reuse_index.functions`):

| Group | What decides it |
|---|---|
| write | Python and SQL: `open(..., "w")`, `write_text`, a dump, `SET TAGS`, `INSERT`, `MERGE`, `CREATE`. Shell: the text is a redirect's target, `tee`'s file, `yq -i`'s file, or a copy's last argument |
| read | Python and SQL: `open`, `read_text`, a load, `exists`, `FROM`, `SHOW TAGS`. Shell: a copy's source, `<`, `[ -f ]`, a tool reading it (`cat`, `sed`, `grep`, `jq`, `yq`, `awk` ...) |
| constant | a Python module constant holds it; the constant's uses follow, one hop, marked `via NAME` |
| names | code that names it otherwise (an argument to the script's own function, a message) |
| comment | the file type's comment mark, or a Python docstring |
| doc | `.md`, `.rst`, `.txt` |

The groups come from the line alone, so check a line before relying on its group. It doesn't follow calls:
that's what a build's `callers` and `trace` add. When `rg` would do (one exact name, few hits), use `rg`.
Measured 2026-11-20 on the tests repo: `_plan.yaml`, 18 sites (4 write, 7 read, 3 names, 2 comment and
2 doc after the fixes above); `lfc_medallion_route` found through `ROUTE_TAG` to `routes_to_apply()`;
`-- name:` found the gold header's one reader (`sed -n 's/^-- name: *//p'` in `debezium-zerobus.sh`).

**An I/O index first, where one is set up.** repos.json `"io_index": {"repo", "command", "scope", "label"}` names
a repo (from the reuse skill's repo lists) with a command that prints one JSON fact per line for a needle
(`<command> <needle> --json`) and a YAML file whose `repos:` keys are the repos it covers. When a folder
searched is one of them, it answers first from its parsed index: the operation (write, delete, read, run, call), where it runs (laptop, VM
host), the function, the sub-commands it runs under (merged into one line per site) and the data key a value
came from. Sites on the target come first, then those that only use a value read from it (`via`). Those are
facts from the code, not guesses from the line; the text groups follow for what it doesn't track (names,
comments, docs, files outside its scope). If it fails, the output says so on its first line and the text
groups still print. No `io_index`: text matches only. `WHO_READS_NO_INDEX=1` leaves it out. Tried 2026-11-20 on
a tools repo: a registry file, 7 sites on it (3 write, 3 read in one module) and 87 via, in 1.7 s.

Any git repo builds: one not in `~/.claude/blackbox/repos.json` takes defaults (its folder from
the reuse skill's repo lists or the argument, `origin/main`, the whole repo but tests and `node_modules`, no
versions), and says so. Add an entry for sparse paths, another ref, or `versions`.

## Across commits

Every snapshot is kept per commit, so the map moves with the code and older states stay comparable.
`history` builds one per day (the day's last commit) or per commit, for the commits that touch the repo's
mapped paths, then leaves the worktree at the ref's head. `changes` diffs every fact between consecutive
snapshots: REST calls and routes, jobs (trigger, schedule, pause per target), limits, controls, tables.
`when` finds the two snapshots a fact changed between and bisects the commits between them, building
snapshots as it goes (about 30 seconds each for a 10,000-function app), to the first commit with the new value.

Each snapshot records its scanner version: a hash of the code that shapes a snapshot (the scanning
modules, and the scan functions and constants in blackbox.py; sets hashed sorted). Snapshots from another
version don't compare, so `changes` and `when` leave them out and say how many; `history` rebuilds them.
Editing a command that only reads snapshots doesn't change the version.

## What a build records

Per commit, in `~/.cache/blackbox/<repo>/<commit>/`: `codegraph.db` (CodeGraph's nodes, edges and
unresolved references) and `map.db`:

| Table | Face | From |
|---|---|---|
| `rest` | External calls, served routes, URL literals | ast-grep, with wrappers resolved through parameters, locals and constants |
| `jobs`, `job_targets`, `tasks` | Schedules | Every `databricks.yml` and its includes (dab_jobs): cron or trigger and pause per target, tasks with their files |
| `table_uses` | Inputs and outputs | SQL files, notebook `%sql` cells, `spark.sql` and Spark table calls, ORM classes, `Table()` and Alembic migrations (table_io, pyvalue); a table named by a SQL parameter takes the value its job's task passes |
| `controls` | Controls | Job and task parameters, notebook widgets, env vars, switch or config tables; `documented` when a .md or .rst at the ref names it |
| `limits` | Limits | Numbers named like a bound (max, timeout, window, chars, tokens, ttl...): module constants, class fields and `Field(default=)`, function parameter defaults, config dicts, constructor keywords, SQL config rows (`('name', 30.0)` and `VALUES ... AS v(cols)`), job timeouts and concurrency; Tool Editor step limits from evidence |
| `file_versions` | Versions | repos.json `versions` globs |
| `scripts`, `script_calls` | Graph, across systems | Every script file; each place a script is run, deployed, read or named by path (shell with its variables, Python evaluated by pyvalue), resolved, with its action |
| `imports`, `packages` | Graph, across systems | Python imports (ast; relative ones resolved to their absolute names) and the top-level packages the repo defines |

## How boxes are discovered

Units are jobs and apps (bundles without jobs). A unit's code is its task files plus what its functions
reach through calls, and through classes they create (`code_graph.reach`). Units link by what they share,
weighted by how specific it is: tables both write, a table one writes and the other reads, code both
reach, API families both call. Weighted label propagation clusters them; a job that starts three or more
jobs is a hub, its own box. A box is named by its dominant API family, or its provider when its calls
spread over one provider's APIs (Gmail, Drive and Calendar are `google-workspace`), else the folder its
units' own files share plus its main table word, else its tables' words. Zooming into a box re-clusters
its units on APIs and tables with code counting little, so a crawler splits by source.
`how placed` says which evidence placed each unit. Overrides, all optional, in repos.json per repo:
`"boxes": {"pin": {"<job>": "<box>"}, "rename": {"<box>": "<name>"}, "merge": {"<name>": ["<box>", ...]}}`.

## Several systems

`show a+b` takes repos, or system names from repos.json `systems` (`{"platform": ["platform-agent", "platform-ui"]}`).
Each system is its repos' boxes. Links come from the code:
- **REST:** a call whose path matches a route another system serves. Paths are compared from their end
  (base URLs and router prefixes differ), with holes and `{id}` as wildcards. A match needs one
  distinctive segment, not only `api`, `v1` or `info`. Databricks platform paths (`/api/2.0/`, SCIM)
  never match an app's routes. Routes are read with Python's parser (router prefixes joined) and from
  Express-style `router.get("/x")` in TypeScript.
- **Tables:** one system writes a table another reads.
- **Imports:** a Python import of a top-level package another system defines and this one doesn't (a folder with
  `__init__.py` whose parent has none), whether a checkout put it on `sys.path` or it's installed: the module name
  links them. Each build records the `imports` (file, line, module, names; a relative import resolved against its file's package,
  marked `relative`: it can't cross systems, but the face is complete) and `packages` faces. Measured
  2026-11-25: a tools repo to a tests repo, 26 import links, which the REST and table links missed.
- **Script paths (runs, deploys, reads, names):** a script one system runs, deploys, reads or names by path that
  the other system has. The link's kind is that action:
  - **Python:** every string expression evaluated with pyvalue (`+`, f-strings, `os.path.join`, `Path /`, a
    comprehension over constants, a `for` loop's variable, module constants), its action from where it flows:
    `subprocess`/`os.system`, or a list starting with `bash`/`python` runs; an `upload`/`import` call or a spec key
    (`path`, `notebook_path`, `python_file`) deploys; `open`/`read_text`/`exists` reads; anything else names.
  - **Shell:** the script's own `NAME=value` assignments and the script-folder idioms (`$(dirname "$0")`,
    `$(cd "$(dirname "$0")" && pwd)`, `BASH_SOURCE`) put in, `${X:-default}` taking its default, `..` normalized;
    its action from the command: `bash`/`sh`/`source`/`.`/`python`/`uv run` or the path in command position runs,
    `databricks workspace import` / `fs cp` deploys, `cat`/`sed`/`grep`/`jq` reads.
  - **Matching:** the resolved path's literal tail (after the last variable, `~` or `..` left) must match a file
    there by whole segments and none here; a bare file name only when one file there has it. Each build records the
    `scripts` and `script_calls` (path as written, as resolved, tail, action) faces.
  - **Followed:** a path passed to a function takes what the function does with that parameter (found by name
    across the repo; a name defined twice with different results is left out; three passes for a helper calling a
    helper); a module-level constant takes the strongest of its uses (a loop or comprehension over it counts as its
    variable's uses, a method called on the path, `(sdir / s).read_text()`, as that method); shell: a function's
    `$1`..`$9` paths filled from each call's arguments, and a `source`d file's assignments (two levels).
  - **Measured 2026-11-25,** a tools repo and a tests repo: 26 imports; the tools repo runs 9 of the tests repo's
    scripts, deploys 4, reads 10 (a `SCRIPTS` list it reads and copies to a VM) and names 47 (messages, help text);
    the tests repo runs 2 of the tools repo's.
  - **Not followed yet:** methods of objects passed around (a path stored on `self`), dynamic dispatch, a value
    across several files' constants, shell arrays and `eval`. A bare-name match (`$T/server.py`) is a lead to check.
- **Both call:** API families both call. An overlap, not a link between them.

**Evidence beyond the code:** repos.json `evidence` lists JSONL files of units the repo's code doesn't show
(`{"kind": "unit" | "executor" | "read" | "write" | "call", "unit": ...}`). An exporter can write one
for a platform's tools and scheduled jobs that live outside the repo. An executor ties a tool to
the code that implements it: the files that name the executor in quotes and make REST calls, so the tool
gets that code's calls. Tables that differ only by an environment suffix (`orders_dev` and `orders`) are the same
logical table across systems, and a table named by a SQL parameter (`IDENTIFIER(:orders_table_fqn)`) takes the
value the job's task passes.

A repo without bundle jobs gets its code packages as units, split until no package holds more than
a quarter of its code; so does code in a repo that no job or app runs (an older REST app kept beside the new one).

Box names: repos.json `"blackbox": {"container_dirs": [...], "name_noise": [...]}`. `container_dirs` are top folders
whose next folder names the part (a monorepo's `apps/<name>`); `name_noise` are words left out of a job group's name
(the product's own name, which every job carries). Both empty by default.

## Shared code

Shared units (reuse-first masters in `~/.claude/reuse-first/shared/`, vendored here; change the master,
then `reuse.py vendor sync <unit>`, never a copy):
- `codegraph`: `codegraph_build.py`, `code_graph.py` (also used by other code tools).
- `dab_jobs`: `dab_jobs.py` .
- `table_io`: `table_io.py` and `pyvalue.py` .

`scripts/codegraph_build.py` (the pinned CodeGraph install, the sparse worktree, the index and a snapshot
per commit) and `scripts/code_graph.py` (the read-only graph: enclosing function, callers, caller chains
with inferred instance calls, neighboring files), with `tests/test_code_graph.py`, are vendored copies of
the shared unit `codegraph`; other repos' tools vendor the same unit. Change the master in `~/.claude/reuse-first/shared/codegraph/`, then
`reuse.py vendor sync codegraph` in each repo; never edit a copy.

## Known gaps

- CodeGraph doesn't parse SQL. SQL pipeline steps come from the bundle's job definitions (to build).
- A notebook's entry point is the job that runs it, not a function: traces stop at the notebook's
  top-level function until the schedules face joins jobs to files.
- Table names built inside a called function from its parameters (`settled_outcomes_query(ledger, log)`)
  stay as holes (`{ledger}`): pyvalue doesn't follow values across calls yet.
- SQL-parameter tables take the bundle's default variables, not each target's: the environment-suffix
  match covers the common case (`_dev` against prod names).
- Hundreds of tools with no shared evidence become one-unit boxes; the systems view hides those that don't
  link to the other system.
