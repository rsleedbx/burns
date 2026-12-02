---
name: reuse
description: >-
  Find what already does the job before writing it: functions, scripts, SQL objects, YAML, reference pages,
  constants and skills across all your repos and worktrees (reuse.py find), and use or extend them instead
  of writing new code. Also shared copies of one master for a repo that must keep its own code (vendor add,
  status, sync, promote). Holds the code index that the nodup and seams skills read. Use before writing a
  function, helper, script, file format or design, and when copying code into another repo.
---

# Reuse

Before writing code, **find** what already does the job and use or extend it; when a repo must keep its own
copy, take a copy of one master (**vendor**), not a variant. Two costs this avoids: the same logic in two
places (they drift, and a fix lands in one), and new code where an existing function already does the job.

The other two halves: **seams** (`~/.claude/skills/seams`) says where code belongs as it grows, and
**nodup** (`~/.claude/skills/nodup`) catches a copy when it's written. Overview: `~/.claude/skills/CODE-TOOLS.md`.

The scripts are the skill (standard library only, `python3 -I`). Run them; don't improvise.
`R=~/.claude/skills/reuse/scripts` (find, vendor), `N=~/.claude/skills/nodup/scripts` (duplicates), `SE=~/.claude/skills/seams/scripts` (structure).

## Before working in a repo you didn't write

Map it first with the `blackbox` skill (`~/.claude/skills/blackbox`): its REST calls, who calls what,
and which version each file belongs to, at the ref you'll work on. Then search it as below.

## Before writing a function, helper or script

1. **Search by what the code will do:** `python3 -I $R/reuse.py find <words>`: functions and
   skills across your repos (those in `repos.json`, any repo you've edited in, your `~/.claude`
   skills and shared masters), matched on name, doc line or skill description, path, and the words
   in the code (identifiers and named strings, such as `connect_over_cdp`). It also finds what isn't a
   function but gets reused like one: SQL objects (each `CREATE ... VIEW/TABLE/FUNCTION` and a file's header
   comments, such as `-- name:` lines), YAML files and their named list items (a schema's `signals:` entry),
   headings in `references/` and `docs/` pages and in SKILL.md bodies, and Python module constants
   (`ROUTE_TAG = "lfc_medallion_route"`). Worktrees of one clone show once, from the main checkout, tagged
   `[also on <branch>]`, `[only on <branch>]` or `[uncommitted]`. The repo you're in ranks first among
   equals; `--repo <name>` (repeatable) searches only those; results under 40% of the top score are
   dropped (`--all` keeps them). `--code` searches functions, constants and SQL objects only: pages that
   mention every word otherwise fill the top results (porting a script, look for the owners with `--code`). A long function whose code merely holds every word gets no bonus for
   it: a match needs a word in a name, doc line or path. Also `rg` for the exact call you're about to
   write (the command, the API path).
   **Before proposing a design** that adds a module, a format or a contract, run `find` too (and
   `seams --plan`): the pieces may already exist.
   **By meaning:** `python3 -I $R/reuse.py near <file> <function> [-k 8]` lists the functions of the file's repo
   nearest one you've drafted, by code embeddings (`meaning.py`: a Databricks serving endpoint, default
   `databricks-gte-large-en`, through `databricks api post`, so no token is handled; vectors cached by the code's
   hash in `~/.cache/reuse-first/meaning.sqlite`). It finds the same job written in other words, which `find` and the
   rules miss. Its scores are compressed (half of all pairs are above 0.70): read the ranking, not the number.
   A function in the repo you're in carries where **seams** says its job lives: `seams: owns X`, or `seams: X is
   mostly in F (fns)`: extend F, not the match beside it.
   When a repo you search has a toolbox, `find` ends with the **toolbox default** for a job the words name.
2. **Use it, or extend it** (a parameter, a field, a subcommand), instead of a new function beside it.
   For a common job (arguments, HTTP calls, a query over files), take the repo's toolbox default (below).
3. **Needs its own copy?** A repo that must be self-contained (a public skill, a script run on its
   own) gets a shared unit's copy: `vendor add`, never a hand copy.

## Shared units (master and copies)

```bash
python3 -I $R/reuse.py vendor units                          # what exists
python3 -I $R/reuse.py vendor register <unit> <file>...      # make or update a master
python3 -I $R/reuse.py vendor add <unit> --dest <dir>        # in a repo: take a copy
python3 -I $R/reuse.py vendor status [--all]                 # current, stale, drift, missing
python3 -I $R/reuse.py vendor sync [<unit>] [--force]        # update stale copies
python3 -I $R/reuse.py vendor promote <copied file>          # a copy's change becomes the master's
```

Masters are in `~/.claude/reuse-first/shared/<unit>/`, listed in `shared/registry.json`. A repo's
copies are in its `.vendored.json` with the master's hash. Each copy's first comment line marks it as
a vendored copy and names no repo or path, so copies can live in public repos (the public-repo guard
still checks them). The index leaves copies out, so new code matches the master, not five copies.

## The toolbox (one default tool per job)

A repo states the tool it uses for each common job in `toolbox.yaml` or `toolbox.json`, at its root or in
`.claude/` (repos.json `"toolbox": {"<repo>": "<path>"}` names another place). Each job has a `default`, `match`
regexes (a code file that matches uses the default) and `also` (second ways: name -> regexes); `repos:` lists the
other repos that follow it. Format: `toolbox.py`'s docstring. A second way, or a new dependency, needs a reason in
the PR (what it replaces, why the default doesn't do it).

```bash
python3 -I $R/reuse.py toolbox [--repo <name>]...   # per job: files on the default, files on each second way
```

`nodup.py review` lists the second ways each day. A YAML toolbox needs PyYAML (run with a Python that has it);
JSON needs nothing.

## Config and tuning

`~/.claude/reuse-first/repos.json` (your data, apart from this skill's code): the repos to index besides
any repo you edit in (remembered in `seen-repos.json`; one over 20,000 files, such as a monorepo, is left
out and listed in `big-repos.json`), `info_only` repos (reported, not reminded), `ignore` globs for known
copies (per-agent plugin bundles generated from skills/), and `thresholds` overrides. Measured on
2026-11-18 over 7 repos (4,600 functions): the three duplicates a tools repo had removed all match
(the old token rule caught none), and 576 pairs flagged, down from 2,063, after leaving out generated
plugin copies, lists of states read as commands, and effects shared by more than 30 functions.

## Limits

- Python, TypeScript/JavaScript and shell functions are compared as code. Python functions come from Python's
  parser; shell, JS and TS from ast-grep's syntax tree when it's installed (one run per repo on an index build,
  one call per file in the hook, about 0.25 s), else from a regex and brace scan that can misplace an end
  (measured: 2 of 608 shell functions in the tests repo). `REUSE_FIRST_NO_AST_GREP=1` forces the scan. SQL, YAML, reference pages,
  SKILL.md sections and Python constants are found by `find` but never compared as duplicates; other
  languages aren't indexed.
