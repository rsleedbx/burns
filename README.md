# BURNS

Code tools for Claude Code that keep a codebase modular as it grows: **B**lackbox, **U**nique, **R**euse, **N**odup,
**S**eams. Each is a Claude Code skill with scripts; three of them also run as hooks on every edit and commit.

| Skill | Job |
|---|---|
| [seams](skills/seams/SKILL.md) | Where code belongs: a concern spread over several files, and the module that should own it. Hook after each edit, check before each commit |
| [reuse](skills/reuse/SKILL.md) | `find` before writing: the functions, scripts and skills across your repos that already do the job. Vendored copies (`vendor add/sync`) |
| [nodup](skills/nodup/SKILL.md) | Catches a copy as it is written (hook before each edit), and a report of the copies already there |
| [blackbox](skills/blackbox/SKILL.md) | A map of a repo at a git ref: inputs, outputs, controls, limits, REST calls, call graph, schedules; who reads or writes a name |

How they fit together, the tools each uses, where the data lives and what each hook covers: [CODE-TOOLS.md](CODE-TOOLS.md).

## Install

```bash
git clone <this repo> ~/src/burns
python3 ~/src/burns/install.py           # links skills into ~/.claude/skills, adds the hooks, makes repos.json
python3 ~/src/burns/install.py --check   # what is and isn't installed
```

Then list your repos in `~/.claude/reuse-first/repos.json` (see [repos.example.json](repos.example.json)). The links
point at the checkout, so `git pull` updates every session. An existing `~/.claude/skills/<name>` folder is left
alone unless you pass `--replace`, which moves it to a backup first.

Needs: Python 3.9+ (the hooks use the standard library only), git. Optional: [ast-grep](https://ast-grep.github.io)
(shell and JS/TS functions, REST call sites), Node for jscpd and CodeGraph (blackbox `build`), PyYAML (bundle jobs),
and the Databricks CLI signed in to a workspace for the judge and code embeddings (`judge`, `meaning` in repos.json).
Without the optional parts the tools fall back and say so.

## Tests

```bash
for s in blackbox nodup reuse seams; do (cd skills/$s && python3 -m pytest -q tests); done
```
