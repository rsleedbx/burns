## Support

Databricks does not offer official support for this repository. For an issue, open a GitHub issue; it is looked at on
a best effort basis.

## Third-party software

This repository does not include third-party code. It uses these tools, which you install, or which it installs when
you agree:

| Tool | Used for | License |
|---|---|---|
| git | Repos, refs, history | GPL-2.0 |
| Databricks CLI | The judge (`ai_decide`) and code embeddings, when set in repos.json | Databricks License |
| ast-grep | Shell and JS/TS functions, REST call sites | MIT |
| Node.js (npx, npm) | Runs jscpd and CodeGraph | MIT |
| jscpd | Copied blocks across repos (nodup) | MIT |
| CodeGraph (`@colbymchenry/codegraph`) | Call graph for blackbox `build` | MIT |
| PyYAML | Bundle jobs (blackbox) | MIT |
| pytest | Tests | MIT |
