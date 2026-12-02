"""reuse: find existing code before writing; shared copies for a repo that must keep its own.

    reuse.py find <words>... [--repo <name>]... [--all] [--code] [-n 15]   # existing functions, SQL, YAML, docs,
                                                     # constants and skills for a job (name, doc, path, code);
                                                     # --code: functions, constants and SQL only (no pages)
    reuse.py index                             # rebuild the index of your repos
    reuse.py toolbox [--repo <name>]...        # per job: files on the repo's default tool, and on second ways
                                               # (toolbox.yaml/.json in the repo: toolbox.py)
    reuse.py vendor register <unit> <file>... [--description ...] [--base <dir>]
    reuse.py vendor add <unit> --dest <dir>    # in a repo: copy a unit in
    reuse.py vendor status [--all]             # copies here (or in every configured repo)
    reuse.py vendor sync [<unit>] [--force]
    reuse.py vendor promote <copied file>      # a copy's edit becomes the master's
    reuse.py vendor units

The index (reuse_index.py) is the one the nodup and seams skills read too. Standard library only. Repos come from
~/.claude/reuse-first/repos.json plus any repo you edit in; the index is cached in ~/.cache/reuse-first/index.json
(rebuilt by the nodup hook when a day old).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reuse_index as ri  # noqa: E402
import toolbox  # noqa: E402
import vendor  # noqa: E402


def here_root() -> Path:
    root = ri.repo_root(Path.cwd())
    if root is None:
        raise SystemExit("run this inside a git repo")
    return root


def seams_notes(found: list, here: Path | None) -> dict[tuple[str, str], str]:
    """For the results in the repo you're in: where seams says each function's job lives (the seams skill). Empty
    when seams isn't installed or the repo is too big to scan here."""
    if here is None or not any(r["root"] == str(here) and r.get("kind", "function") == "function" for _, r, _ in found):
        return {}
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "seams" / "scripts"))
        import seams
    except ImportError:
        return {}
    files = subprocess.run(["git", "-C", str(here), "ls-files"], capture_output=True, text=True, check=False).stdout
    if sum(ri.is_code(Path(x)) for x in files.split()) > 5000:
        return {}
    rows = seams.scan(seams.repo_scope(here))
    return {(r["path"], r["name"]): seams.where(rows, r["path"], r["name"]) for _, r, _ in found
            if r["root"] == str(here) and r.get("kind", "function") == "function"}


def cmd_vendor(a: argparse.Namespace) -> int:
    if a.action == "units":
        for name, u in sorted(vendor.registry()["units"].items()):
            print(f"{name}: {', '.join(u['files'])} - {u.get('description', '')}")
        return 0
    if a.action == "register":
        base = Path(a.base) if a.base else None
        for p in vendor.register(a.args[0], [Path(x) for x in a.args[1:]], a.description or "", base):
            print(f"master {p}")
        return 0
    if a.action == "add":
        for rel in vendor.add(here_root(), a.args[0], a.dest or "."):
            print(f"copied {rel}")
        return 0
    if a.action == "status":
        roots = [Path(p).expanduser() for p in ri.load_config().get("repos", {}).values()] \
            if a.all else [here_root()]
        bad = 0
        for root in roots:
            for c in vendor.status(root) if root.is_dir() else []:
                bad += c["state"] != "current"
                print(f"{c['state']:<8} {root.name}/{c['dest']} <- {c['unit']}/{c['file']}")
        return 1 if bad else 0
    if a.action == "sync":
        for c in vendor.sync(here_root(), a.args[0] if a.args else None, a.force):
            print(f"{c['state']:<18} {c['dest']}")
        return 0
    if a.action == "promote":
        c = vendor.promote(here_root(), a.args[0])
        print(f"master {vendor.master_path(c)} updated from {a.args[0]}; sync the other repos' copies")
        return 0
    return 2


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("index")
    tb = sub.add_parser("toolbox")
    tb.add_argument("--repo", action="append", help="only the toolboxes that cover this repo (repeatable)")
    f = sub.add_parser("find")
    f.add_argument("words", nargs="+")
    f.add_argument("--repo", action="append", help="only this repo (repeatable; a worktree's name finds its clone)")
    f.add_argument("--all", action="store_true", help="also the weak results (under 40%% of the top score)")
    f.add_argument("--code", action="store_true", help="functions, constants and SQL objects only (no docs, skills, YAML)")
    f.add_argument("-n", type=int, default=15)
    nr = sub.add_parser("near", help="functions that do what one does, by meaning (code embeddings), in its repo")
    nr.add_argument("file")
    nr.add_argument("function")
    nr.add_argument("-k", type=int, default=8)
    v = sub.add_parser("vendor")
    v.add_argument("action", choices=["units", "register", "add", "status", "sync", "promote"])
    v.add_argument("args", nargs="*")
    v.add_argument("--dest")
    v.add_argument("--description")
    v.add_argument("--base", help="register: keep each file's path under this folder (a whole skill)")
    v.add_argument("--all", action="store_true")
    v.add_argument("--force", action="store_true")
    a = ap.parse_args()

    if a.cmd == "vendor":
        return cmd_vendor(a)
    if a.cmd == "near":
        import meaning
        return meaning.main(["near", a.file, a.function, "-k", str(a.k)])
    if a.cmd == "toolbox":
        boxes = toolbox.toolboxes(a.repo, ri.repo_root(Path.cwd()))
        if not boxes:
            print("no toolbox: add toolbox.yaml or toolbox.json to a repo (format: toolbox.py)")
        for box in boxes:
            print(toolbox.table(box))
        return 1 if any(b["error"] for b in boxes) else 0
    if a.cmd == "index":
        data = ri.build([r for r in [ri.repo_root(Path.cwd())] if r])
        for root, repo in data["repos"].items():
            kinds: dict[str, int] = {}
            for r in repo["rows"]:
                kinds[r.get("kind", "function")] = kinds.get(r.get("kind", "function"), 0) + 1
            print(f"{repo['name']}: " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) + f" ({root})")
        return 0
    data = ri.load() or ri.build([r for r in [ri.repo_root(Path.cwd())] if r])
    if a.cmd == "find":
        found = ri.find_grouped(a.words, data, n=a.n, repos=a.repo, here=ri.repo_root(Path.cwd()), show_all=a.all,
                                  kinds={"function", "const", "sql"} if a.code else None)
        if not found:
            print("no match" + (f" in {', '.join(a.repo)}" if a.repo else ""))
        placed = seams_notes(found, ri.repo_root(Path.cwd()))
        for score, r, note in found:
            note = "; ".join(x for x in (note, placed.get((r["path"], r["name"]), "")) if x)
            kind = f"{r['kind']} " if r.get("kind") in ("skill", "sql", "yaml", "doc", "const") else ""
            doc = r["doc"][:140] if r["doc"] else ""
            print(f"{score:>3} {kind}{r['repo']}:{r['path']}:{r['line']} {r['name']}" + (f" - {doc}" if doc else "")
                  + (f"  [{note}]" if note else ""))
        here = ri.repo_root(Path.cwd())
        jobs = toolbox.defaults_for(a.words, a.repo or ([ri.repo_name(here)] if here else None), here)
        if jobs:
            print("\ntoolbox default for this job (use it; a second way needs a reason):")
            for repo, job, default in jobs:
                print(f"  {repo}: {job}: {default}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
