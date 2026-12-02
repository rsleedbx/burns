#!/usr/bin/env python3
"""iograph.py <repo>: functions as boxes by what they take in and give out, from the repo's contracts and glossary.

Before a function is written, its contract is one line in a contracts.txt beside the code:

    lfc_source_catalog.introspect.flavor: which engine a POSTGRESQL connection reaches | session, connection, [source] -> flavor
    scripts/size.py:main: a source's size rows as tables.csv | connection, engine, [source] -> size rows, [files]

(the function as a dotted module path found under the file's folder, or path:function; one sentence; inputs -> outputs,
each a noun of the glossary; [x] is an outside read or write). glossary.txt at the repo root gives each noun one
meaning and the words not to use for it:

    flavor: the engine behind a connection type that covers several, read from version()
    connection type: UC's type of a connection: POSTGRESQL, MYSQL, ... (not: engine)

The report: 1. nouns no glossary term names; 2. who makes and who takes each noun, a noun made in 2+ modules being a
seam (a maker that only calls another maker of it, a wrapper, isn't counted); 3. functions clustered by the nouns they
share, against the module each lives in; 4. parameter names the glossary says not to use for their input; 5. functions
in a contracted module with no contract. hook_notes() is what seams_hook adds after an edit. Standard library only.
"""
from __future__ import annotations

import ast
import itertools
import re
import subprocess
import sys
from pathlib import Path

GLOSSARY = "glossary.txt"
CONTRACTS = "contracts.txt"
LINE = re.compile(r"^(?P<fn>[\w./-]+(?::\w+)?):\s*(?P<does>[^|]+?)\s*\|\s*(?P<ins>.*?)\s*->\s*(?P<outs>.*)$")
TERM = re.compile(r"^(?P<term>[^:#]+?):\s*(?P<means>.*?)\s*(?P<generic>\(generic\))?\s*(?:\(not:\s*(?P<not>[^)]*)\))?\s*$")


def _files(root: Path, name: str) -> list[Path]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard",
                          f"*{name}", name], capture_output=True, text=True,
                         check=False).stdout.split()
    return [root / p for p in dict.fromkeys(out) if Path(p).name == name]


def glossary(root: Path) -> dict[str, dict]:
    """{term: {"means", "not": [word]}} from glossary.txt ({} without one)."""
    p = root / GLOSSARY
    out: dict[str, dict] = {}
    if not p.is_file():
        return out
    for ln in p.read_text().splitlines():
        m = TERM.match(ln.strip()) if ln.strip() and not ln.lstrip().startswith("#") else None
        if m:
            out[m["term"].strip().lower()] = {"means": m["means"], "generic": bool(m["generic"]),
                                              "not": [w.strip().lower() for w in (m["not"] or "").split(",") if w.strip()]}
    return out


def _nouns(text: str) -> list[str]:
    """The nouns of one side; "-" is none: a helper whose values aren't the repo's data (a quote doubled)."""
    return [n.strip() for n in text.split(",") if n.strip() and n.strip() != "-"]


def noun(n: str) -> str:
    return n.strip("[] ").lower()


def _resolve(base: Path, fn: str) -> tuple[Path | None, str]:
    """(the file, the function's name) of a contract's fn."""
    if ":" in fn:
        path, name = fn.rsplit(":", 1)
        p = base / path
        return (p if p.is_file() else None), name
    parts = fn.split(".")
    for k in range(len(parts) - 1, 0, -1):
        rel = Path(*parts[:k]).with_suffix(".py")
        hits = sorted(base.rglob(str(rel)))
        if hits:
            return hits[0], ".".join(parts[k:])
    return None, parts[-1]


def contracts(root: Path) -> list[dict]:
    """Every contract line of the repo: {fn, does, ins, outs, file, name, at (contracts file:line)}."""
    out = []
    for cf in _files(root, CONTRACTS):
        for i, ln in enumerate(cf.read_text().splitlines(), 1):
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            m = LINE.match(ln.strip())
            if not m:
                out.append({"fn": ln.strip(), "bad": True, "at": f"{cf.relative_to(root)}:{i}"})
                continue
            f, name = _resolve(cf.parent, m["fn"])
            out.append({"fn": m["fn"], "does": m["does"], "ins": _nouns(m["ins"]), "outs": _nouns(m["outs"]),
                        "file": f, "name": name, "at": f"{cf.relative_to(root)}:{i}"})
    return out


def _module(c: dict, root: Path) -> str:
    return str(c["file"].relative_to(root)) if c.get("file") else c["fn"]


def _def(path: Path | None, name: str, text: str | None = None):
    if path is None and text is None:
        return None
    try:
        tree = ast.parse(text if text is not None else path.read_text())
    except (SyntaxError, OSError):
        return None
    *cls, fn = name.split(".")
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn:
            return n
    return None


def _calls(node) -> set[str]:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


def makers(cs: list[dict]) -> dict[str, list[dict]]:
    """{noun: the contracts that make it}, a wrapper (it calls another maker of the noun) left out when another
    maker remains."""
    by: dict[str, list[dict]] = {}
    for c in cs:
        for n in c["outs"]:
            by.setdefault(noun(n), []).append(c)
    for n, ms in by.items():
        names = {m["name"].split(".")[-1] for m in ms}
        keep = []
        for m in ms:
            d = _def(m.get("file"), m["name"])
            if d is not None and (_calls(d) & (names - {m["name"].split(".")[-1]})):
                continue
            keep.append(m)
        by[n] = keep or ms
    return by


def clusters(cs: list[dict], share: float = 0.5, generic: float = 0.4,
             common_terms: set[str] = frozenset()) -> list[tuple[list[dict], list[str]]]:
    """Groups of contracts linked by the nouns they share (Jaccard >= share), each with its most shared nouns;
    outside things ([x]), the glossary's (generic) terms and nouns in more than `generic` of the contracts (a session:
    every reader takes one) don't link."""
    count: dict[str, int] = {}
    for c in cs:
        for n in {noun(x) for x in c["ins"] + c["outs"] if not x.startswith("[")}:
            count[n] = count.get(n, 0) + 1
    common = {n for n, k in count.items() if k > generic * len(cs)} | set(common_terms)
    sets = [{noun(x) for x in c["ins"] + c["outs"] if not x.startswith("[")} - common for c in cs]
    link = {i: set() for i in range(len(cs))}
    for a, b in itertools.combinations(range(len(cs)), 2):
        if sets[a] and sets[b] and len(sets[a] & sets[b]) / len(sets[a] | sets[b]) >= share:
            link[a].add(b)
            link[b].add(a)
    seen, out = set(), []
    for i in range(len(cs)):
        if i in seen:
            continue
        comp, todo = set(), [i]
        while todo:
            x = todo.pop()
            if x not in comp:
                comp.add(x)
                todo += link[x]
        seen |= comp
        if len(comp) > 1:
            freq: dict[str, int] = {}
            for x in comp:
                for n in sets[x]:
                    freq[n] = freq.get(n, 0) + 1
            top = sorted(freq, key=lambda n: (-freq[n], n))[:3]
            out.append(([cs[x] for x in sorted(comp)], top))
    return out


def term_clashes(c: dict, g: dict, node=None) -> list[str]:
    """A parameter named with a word the glossary says isn't the noun the contract takes there."""
    node = node if node is not None else _def(c.get("file"), c["name"])
    if node is None:
        return []
    ins = {noun(n) for n in c["ins"]}
    out = []
    for p in (a.arg for a in node.args.args + node.args.kwonlyargs):
        w = p.replace("_", " ").lower()
        if w in ins:
            continue
        for n in ins:
            if w in (g.get(n, {}).get("not") or []):
                out.append(f"{c['fn']}({p}): it takes '{n}', which the glossary says isn't '{w}': name it "
                           f"{n.replace(' ', '_')}")
    return out


def report(root: Path) -> str:
    g, cs = glossary(root), contracts(root)
    good = [c for c in cs if not c.get("bad")]
    lines = [f"# iograph: {root.name} ({len(good)} contracts, {len(g)} glossary terms)", ""]
    bad = [c for c in cs if c.get("bad")]
    if bad:
        lines += ["## Lines that aren't `fn: sentence | inputs -> outputs`", *[f"- {c['at']}: {c['fn']}" for c in bad], ""]
    known = set(g)
    unknown = sorted({(noun(n), c["fn"]) for c in good for n in c["ins"] + c["outs"] if noun(n) not in known})
    lines += ["## 1. Nouns no glossary term names", *([f"- `{n}` ({fn})" for n, fn in unknown] or ["- none"]), ""]
    lines += ["## 2. Who makes and who takes each noun",
              "A **seam**: made in 2+ modules from the same input (a shared noun, or the same outside read); made from",
              "different inputs, it's one format with several makers (statschema's schema document from a source or bronze).", ""]
    generic = {t for t, d in g.items() if d.get("generic")}
    take: dict[str, list[str]] = {}
    for c in good:
        for n in c["ins"]:
            take.setdefault(noun(n), []).append(c["fn"])
    mk = makers(good)

    def basis(m):   # what a maker makes it from: its own nouns, and any outside read
        return {noun(x) for x in m["ins"] if x.startswith("[") or noun(x) not in generic}

    def seam(ms):
        by_mod: dict[str, list] = {}
        for m in ms:
            by_mod.setdefault(_module(m, root), []).append(m)
        return [(a, b) for a, b in itertools.combinations(ms, 2)
                if _module(a, root) != _module(b, root) and basis(a) & basis(b)]
    for n in sorted((n for n in mk if n not in generic), key=lambda n: (-len(seam(mk[n])), n)):
        pairs = seam(mk[n])
        flag = (" **seam: " + "; ".join(f"{a['fn']} and {b['fn']} from {', '.join(sorted(basis(a) & basis(b)))}"
                                        for a, b in pairs) + "**") if pairs else ""
        lines.append(f"- `{n}`{flag}: made by {', '.join(m['fn'] for m in mk[n])}; taken by "
                     f"{', '.join(take.get(n, [])) or 'none here'}")
    lines += ["", "## 3. Clusters by shared nouns"]
    for comp, top in clusters(good, common_terms={t for t, d in g.items() if d.get("generic")}):
        mods = sorted({_module(c, root) for c in comp})
        lines.append(f"- {', '.join(c['fn'] for c in comp)}: mostly {', '.join(top)}"
                     + (f" (across {len(mods)} modules)" if len(mods) > 1 else ""))
    lines += ["", "## 4. Parameter names against the glossary"]
    clashes = [x for c in good for x in term_clashes(c, g)]
    lines += [f"- {x}" for x in clashes] or ["- none"]
    lines += ["", "## 5. Functions with no contract, in modules that have contracts"]
    files = {c["file"] for c in good if c.get("file")}
    named = {(c["file"], c["name"].split(".")[-1]) for c in good}
    missing = []
    for f in sorted(files):
        for n in ast.parse(f.read_text()).body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_") \
                    and (f, n.name) not in named:
                missing.append(f"{f.relative_to(root)}:{n.name}")
    lines += [f"- {x}" for x in missing] or ["- none"]
    return "\n".join(lines) + "\n"


def hook_notes(root: Path, path: Path, text: str, before: str) -> str:
    """After an edit: a parameter the glossary says is misnamed, and a new public function in a contracted module with
    no contract line ('' when neither)."""
    cs = [c for c in contracts(root) if not c.get("bad") and c.get("file") and c["file"].resolve() == path.resolve()]
    if not cs:
        return ""
    g = glossary(root)
    notes = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return ""
    for c in cs:
        node = _def(None, c["name"], text)
        notes += term_clashes(c, g, node)
    old = set()
    try:
        old = {n.name for n in ast.parse(before).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    except SyntaxError:
        pass
    named = {c["name"].split(".")[-1] for c in cs}
    at = cs[0]["at"].rsplit(":", 1)[0]
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_") \
                and n.name not in old and n.name not in named:
            notes.append(f"{path.name}:{n.name} has no contract: add `<module>.{n.name}: <one sentence> | <inputs> -> "
                         f"<outputs>` to {at}, with nouns from {GLOSSARY}")
    return ("iograph (contracts and glossary): " + "; ".join(notes)) if notes else ""


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip())
        return 2
    sys.stdout.write(report(Path(argv[0]).resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
