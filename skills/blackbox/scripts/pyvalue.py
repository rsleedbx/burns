# Vendored copy of shared unit 'table_io': edit the master, then run `reuse.py vendor sync` (any other edit shows as drift).
"""What strings a Python expression can be, read from the source: constants, f-strings, `+`, `.format`, names,
paths (`/` on a Path, `os.path.join`, `Path(...)`), and the elements of a list, tuple or comprehension (a `for`
loop's variable is each element of what it loops over).

    from pyvalue import Module
    mod = Module.parse(Path("crawler/notebooks/job.py").read_text())
    mod.values(call.args[0])               # ["SELECT * FROM {INGESTION_CATALOG}.bronze.raw_gmail_messages"]
    mod.values(expr, scope=func_node)      # a function's own assignments first, then the module's

A name resolves to the expressions assigned to it: in the function given as `scope` (assignments before
use aren't ordered, so every assignment counts), then at module level. Unknown parts stay as `{name}`
or `{expression}`, so a value is always a string, with its holes visible. `os.environ.get(K, D)` and
`os.getenv` give D, else `{env:K}`; a notebook widget or a helper called with a literal name and a
literal default (`dbutils.widgets.get("x")`, `_w("x", "d")`, `getArgument("x")`) gives `{param:x}`
(its default is in `Module.params`). Each value list keeps at most `limit` candidates.

Standard library only. Meant as the one shared value evaluator.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import dataclass, field

LIMIT = 8
PARAM_CALLS = ("dbutils.widgets.get", "dbutils.widgets.text", "dbutils.widgets.dropdown", "getArgument")


def _hole(node: ast.AST | str) -> str:
    text = node if isinstance(node, str) else ast.unparse(node)
    return "{" + " ".join(text.split())[:80] + "}"


@dataclass
class Module:
    tree: ast.Module
    assigns: dict[str, list[ast.AST]] = field(default_factory=dict)
    params: dict[str, str] = field(default_factory=dict)  # notebook widget or helper parameter -> default
    env: dict[str, str] = field(default_factory=dict)  # environment variable -> default ("" when none)

    @classmethod
    def parse(cls, text: str) -> Module:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = ast.parse("")
        mod = cls(tree)
        mod.assigns = _assignments(tree.body)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                mod._note_call(node)
        return mod

    # -- values ----------------------------------------------------------------------------------

    def values(self, node: ast.AST, scope: ast.AST | list[ast.AST] | None = None, limit: int = LIMIT) -> list[str]:
        """`scope`: the function the expression is in, or the chain of functions around it, narrowest first
        (a closure sees its outer function's assignments; a nearer one wins)."""
        chain = scope if isinstance(scope, list) else ([scope] if scope is not None else [])
        local: dict[str, list[ast.AST]] = {}
        for fn in reversed(chain):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local.update(_assignments(fn.body))
        return self._ev(node, local, frozenset(), limit)

    def scopes_at(self, line: int) -> list[ast.AST]:
        """The functions around a line, narrowest first."""
        funcs = [n for n in ast.walk(self.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.lineno <= line <= (n.end_lineno or n.lineno)]
        return sorted(funcs, key=lambda f: (f.end_lineno or f.lineno) - f.lineno)

    def _ev(self, node: ast.AST, local: dict[str, list[ast.AST]], seen: frozenset, limit: int) -> list[str]:
        if isinstance(node, ast.Constant):
            return [str(node.value)] if isinstance(node.value, (str, int, float)) else [_hole(node)]
        if isinstance(node, ast.JoinedStr):
            parts = [[str(v.value)] if isinstance(v, ast.Constant) else self._ev(v.value, local, seen, limit)
                     if isinstance(v, ast.FormattedValue) else [_hole(v)] for v in node.values]
            return _product(parts, limit)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return _product([self._ev(node.left, local, seen, limit), self._ev(node.right, local, seen, limit)], limit)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):  # Path(a) / "b"
            return _product([self._ev(node.left, local, seen, limit), ["/"], self._ev(node.right, local, seen, limit)], limit)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):  # a collection: each element's values
            out: list[str] = []
            for e in node.elts:
                out += self._ev(e.value if isinstance(e, ast.Starred) else e, local, seen, limit)
            return list(dict.fromkeys(out))[:limit]
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)) and len(node.generators) == 1 \
                and isinstance(node.generators[0].target, ast.Name):
            g = node.generators[0]
            items = self._ev(g.iter, local, seen, limit)
            inner = {**local, g.target.id: [ast.Constant(v) for v in items]}
            return self._ev(node.elt, inner, seen - {g.target.id}, limit)   # its own variable shadows an outer one
        if isinstance(node, ast.Starred):  # a for loop's variable: each element of what it loops over
            return self._ev(node.value, local, seen, limit)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):  # "%s.x" % name
            fmt, arg = self._ev(node.left, local, seen, limit), self._ev(node.right, local, seen, limit)
            return [f.replace("%s", a, 1) for f, a in itertools.islice(itertools.product(fmt, arg), limit)]
        if isinstance(node, ast.IfExp):
            return list(dict.fromkeys(self._ev(node.body, local, seen, limit) + self._ev(node.orelse, local, seen, limit)))[:limit]
        if isinstance(node, ast.Name):
            if node.id in seen:
                return [_hole(node.id)]
            exprs = local.get(node.id) or self.assigns.get(node.id)
            if not exprs:
                return [_hole(node.id)]
            out: list[str] = []
            for e in exprs:
                out += self._ev(e, local if node.id in local else {}, seen | {node.id}, limit)
            return list(dict.fromkeys(out))[:limit]
        if isinstance(node, ast.Call):
            return self._call(node, local, seen, limit)
        return [_hole(node)]

    def _call(self, node: ast.Call, local: dict, seen: frozenset, limit: int) -> list[str]:
        fname = ast.unparse(node.func)
        lit = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        if fname in ("os.environ.get", "os.getenv") and lit:
            if len(node.args) > 1:
                return self._ev(node.args[1], local, seen, limit)
            return ["{env:" + lit[0] + "}"]
        if _is_param_call(fname, node) and lit:
            return ["{param:" + lit[0] + "}"]
        if isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            fmts = self._ev(node.func.value, local, seen, limit)
            pos = [self._ev(a, local, seen, limit)[0] for a in node.args]
            kw = {k.arg: self._ev(k.value, local, seen, limit)[0] for k in node.keywords if k.arg}
            out = []
            for f in fmts:
                try:
                    out.append(f.format(*pos, **kw))
                except (IndexError, KeyError, ValueError):
                    out.append(f)
            return out[:limit]
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("strip", "lower", "upper", "rstrip", "lstrip"):
            return self._ev(node.func.value, local, seen, limit)
        if fname == "str" and node.args:
            return self._ev(node.args[0], local, seen, limit)
        if fname in ("os.path.join", "posixpath.join", "Path", "pathlib.Path", "PurePosixPath") and node.args:
            parts: list[list[str]] = []
            for i, a in enumerate(node.args):
                parts += ([["/"]] if i else []) + [self._ev(a, local, seen, limit)]
            return _product(parts, limit)
        return [_hole(node)]

    def _note_call(self, node: ast.Call) -> None:
        fname = ast.unparse(node.func)
        args = [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in node.args]
        if fname in ("os.environ.get", "os.getenv") and args and args[0]:
            self.env.setdefault(args[0], args[1] if len(args) > 1 and args[1] is not None else "")
        elif _is_param_call(fname, node) and args and args[0]:
            self.params.setdefault(args[0], args[1] if len(args) > 1 and args[1] is not None else "")


def _is_param_call(fname: str, node: ast.Call) -> bool:
    """A notebook widget, or a helper that reads one: called with a literal name and at most a literal default."""
    if fname in PARAM_CALLS:
        return True
    short = fname.rsplit(".", 1)[-1]
    return (short in ("_w", "widget", "get_param", "param") and 1 <= len(node.args) <= 2
            and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in node.args))


def _assignments(body: list[ast.stmt]) -> dict[str, list[ast.AST]]:
    """name -> every expression assigned to it in these statements (into if/for/with/try, not into defs)."""
    out: dict[str, list[ast.AST]] = {}

    def visit(stmts: list[ast.stmt]) -> None:
        for st in stmts:
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        out.setdefault(t.id, []).append(st.value)
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                out.setdefault(st.target.id, []).append(st.value)
            elif isinstance(st, (ast.For, ast.AsyncFor)) and isinstance(st.target, ast.Name):
                out.setdefault(st.target.id, []).append(ast.Starred(st.iter))   # each element of what it loops over
            elif isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name) and isinstance(st.op, ast.Add):
                prev = out.get(st.target.id, [ast.Constant("")])[-1]
                out.setdefault(st.target.id, []).append(ast.BinOp(prev, ast.Add(), st.value))
            for attr in ("body", "orelse", "finalbody", "handlers"):
                inner = getattr(st, attr, None)
                if isinstance(inner, list) and not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    visit([s for s in inner if isinstance(s, ast.stmt)] + [
                        s for h in inner if isinstance(h, ast.ExceptHandler) for s in h.body])

    visit(body)
    return out


def _product(parts: list[list[str]], limit: int) -> list[str]:
    return ["".join(p) for p in itertools.islice(itertools.product(*parts), limit)]
