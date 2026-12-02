# BURNS

Code tools for Claude Code that keep a codebase modular as it grows: **B**lackbox, **U**nique, **R**euse, **N**odup,
**S**eams. Each is a Claude Code skill with scripts; three of them also run as hooks on every edit and commit.

| Skill | Job |
|---|---|
| [seams](skills/seams/SKILL.md) | Where code belongs: a concern spread over several files, and the module that should own it. Hook after each edit, check before each commit |
| [reuse](skills/reuse/SKILL.md) | `find` before writing: the functions, scripts and skills across your repos that already do the job. Vendored copies (`vendor add/sync`). A repo's toolbox: one default tool per job (`toolbox`) |
| [nodup](skills/nodup/SKILL.md) | Catches a copy as it is written (hook before each edit), a report of the copies already there, and a daily review of merged PRs (`review`) |
| [blackbox](skills/blackbox/SKILL.md) | A map of a repo at a git ref: inputs, outputs, controls, limits, REST calls, call graph, schedules; who reads or writes a name |

How they fit together, the tools each uses, where the data lives and what each hook covers: [CODE-TOOLS.md](CODE-TOOLS.md).

## Install

```bash
git clone https://github.com/rsleedbx/burns.git ~/github/burns
python3 ~/github/burns/install.py           # links skills into ~/.claude/skills, adds the hooks, makes repos.json
python3 ~/github/burns/install.py --check   # what is and isn't installed
```

Then list your repos in `~/.claude/reuse-first/repos.json` (see [repos.example.json](repos.example.json)). The links
point at the checkout, so `git pull` updates every session. An existing `~/.claude/skills/<name>` folder is left
alone unless you pass `--replace`, which moves it to a backup first.

Needs: Python 3.9+ (the hooks use the standard library only), git. Optional: [ast-grep](https://ast-grep.github.io)
(shell and JS/TS functions, REST call sites), Node for jscpd and CodeGraph (blackbox `build`), PyYAML (bundle jobs),
and the Databricks CLI signed in to a workspace for the judge and code embeddings (`judge`, `meaning` in repos.json).
Without the optional parts the tools fall back and say so.

## Setting up the repos a repo needs

[deps.py](deps.py) clones the repos a repo lists in its `deps.json`, fast-forwards them when that is safe (on their
branch, nothing changed, no commits of their own; anything else is reported and left alone) and runs each one's setup,
the repos it needs first. A repo named by two others is set up once; a cloned repo's own `deps.json` is followed too.

```bash
python3 ~/github/burns/deps.py                 # the repo you are in
python3 ~/github/burns/deps.py ~/src/a ~/src/b # several repos
python3 ~/github/burns/deps.py --check         # report only
```

A repo that uses BURNS needs only this in its `deps.json` (burns' own [deps.json](deps.json) says how it is set up):

```json
{"repos": [{"name": "burns", "remote": "https://github.com/rsleedbx/burns.git", "path": "~/github/burns", "env": "BURNS_HOME"}]}
```

Fields, the repo's own `setup`/`check` and optional repos: the top of [deps.py](deps.py).

So that it runs right after a repo's own clone, before burns is there, a repo can keep a copy of it (`bin/deps.py`,
taken with `reuse.py vendor add deps --dest bin`, never by hand). If burns changed after that copy was taken, run
burns' own instead, from the repo's folder: `python3 ~/github/burns/deps.py`.

`install.py` sets `REUSE_FIRST_GLOBAL=1` in Claude Code's settings, so a repo's own reuse hook (one that compares
only with that repo) stays silent and each edit is checked once, by nodup.

## Tests

```bash
python3 -m pytest -q tests
for s in blackbox nodup reuse seams; do (cd skills/$s && python3 -m pytest -q tests); done
```

## License

[Databricks License](LICENSE.md). Support and the third-party tools it uses: [NOTICE.md](NOTICE.md).
