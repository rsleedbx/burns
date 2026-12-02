# Vendored copy of shared unit 'table_io': edit the master, then run `reuse-first vendor sync` (any other edit shows as drift).
"""Which tables code reads and writes: SQL files, SQL in notebooks, and Spark calls in Python.

    from table_io import scan_file
    for f in scan_file(Path("pipelines/06_x.sql"), "pipelines/06_x.sql"):
        f.op, f.table, f.key, f.line       # "write", "account.engagement_events", "account.engagement_events", 61

Reads: FROM, JOIN, MERGE ... USING, `spark.table`, `spark.read.table`, `DeltaTable.forName`.
Writes: INSERT INTO/OVERWRITE, MERGE INTO, CREATE [OR REPLACE] TABLE/VIEW, DELETE FROM, UPDATE, TRUNCATE,
COPY INTO, ALTER TABLE, `saveAsTable`, `insertInto`, `writeTo`. CTE names and subquery aliases aren't
tables. In Python, the SQL or the table name is evaluated (pyvalue): `"SELECT * FROM " + BRONZE + ".x"`
becomes `SELECT * FROM {param:catalog}.bronze.x`. Databricks notebook `%sql` cells count as SQL.

A table's `key` is its last two name parts (schema.table) with holes, backticks and IDENTIFIER() removed,
so `${var.catalog}.bronze.t`, `{param:catalog}.bronze.t` and `bronze.t` after `USE CATALOG` all match. A table
named only by a SQL parameter (`IDENTIFIER(:sai_table_fqn)`) has the key `{sql:sai_table_fqn}`, for the caller
to fill from the job's parameters.

Standard library only (with pyvalue). Shared by the blackbox skill.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from pyvalue import Module

NAME = r"(?:IDENTIFIER\s*\([^)]*\)|`[^`]+`|\$\{[^}]+\}|\{[^}]+\}|:[A-Za-z_]\w*|[A-Za-z_][\w$]*)"
QNAME = rf"{NAME}(?:\s*\.\s*{NAME}){{0,2}}"
WRITE_RES = (
    ("write", re.compile(rf"\bINSERT\s+(?:INTO|OVERWRITE)\s+(?:TABLE\s+)?({QNAME})", re.I)),
    ("write", re.compile(rf"\bMERGE\s+INTO\s+({QNAME})", re.I)),
    ("create", re.compile(
        rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:GLOBAL\s+TEMP(?:ORARY)?\s+)?"
        rf"(?:MATERIALIZED\s+VIEW|STREAMING\s+TABLE|TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", re.I)),
    ("delete", re.compile(rf"\bDELETE\s+FROM\s+({QNAME})", re.I)),
    ("write", re.compile(rf"\bUPDATE\s+({QNAME})\s+(?:AS\s+\w+\s+|\w+\s+)?SET\b", re.I)),
    ("delete", re.compile(rf"\bTRUNCATE\s+TABLE\s+({QNAME})", re.I)),
    ("write", re.compile(rf"\bCOPY\s+INTO\s+({QNAME})", re.I)),
    ("alter", re.compile(rf"\bALTER\s+(?:TABLE|VIEW)\s+({QNAME})", re.I)),
)
READ_RE = re.compile(rf"\b(?:FROM|JOIN|USING)\s+({QNAME})", re.I)
CTE_RE = re.compile(r"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*)([A-Za-z_]\w*)\s+(?:\([^)]*\)\s+)?AS\s*\(", re.I)
NOT_TABLES = {"select", "values", "lateral", "unnest", "explode", "json_table", "read_files", "table", "stream",
              "dual", "current_timestamp", "current_date", "the", "a", "an", "which", "where", "and", "true", "false",
              "null", "then", "as", "else", "end", "when", "case", "interval", "with", "on", "or", "not", "is", "in",
              "each", "every", "all", "any", "it", "its", "this", "that", "these", "there", "here", "both",
              # USING <format> in CREATE TABLE, and Postgres error codes and roles
              "delta", "parquet", "json", "csv", "text", "orc", "avro", "binaryfile", "iceberg", "errcode", "public"}
# FROM inside these isn't a table: IS DISTINCT FROM x, EXTRACT(DAY FROM x), TRIM(BOTH ' ' FROM x), SUBSTRING(x FROM 2)
NOT_TABLE_BEFORE = re.compile(r"(?:\bDISTINCT|\b(?:EXTRACT|TRIM|SUBSTRING|POSITION|OVERLAY)\s*\([^()]*)\s*$", re.I)
SPARK_READ = ("table", "forName", "forPath")
SPARK_WRITE = ("saveAsTable", "insertInto", "writeTo", "toTable")


@dataclass(frozen=True)
class TableUse:
    op: str  # read, write, create, delete, alter
    table: str  # as resolved: "{param:catalog}.bronze.raw_gmail_messages"
    key: str  # schema.table: "bronze.raw_gmail_messages"
    file: str
    line: int
    via: str  # sql, spark


HOLE = re.compile(r"identifier\s*\(.*\)|\$\{.*\}|\{.*\}|:\w+")


def table_key(name: str) -> str:
    """The comparable name: last two parts, lower case, without holes, backticks or IDENTIFIER(). When the
    table's own name is a hole (`cat.{param:table}`), the key is that hole: the table is a parameter."""
    ident = re.fullmatch(r"\s*identifier\s*\((.*)\)\s*", name, re.I | re.S)
    if ident:  # IDENTIFIER(:p) is a SQL parameter; IDENTIFIER(:cat || '.bronze.x') keeps its literal part
        inner = ident.group(1)
        lits = re.findall(r"'([^']*)'", inner)
        if lits:
            return table_key("".join(lits).lstrip("."))
        p = re.fullmatch(r"\s*:(\w+)\s*", inner)
        return "{sql:" + p.group(1).lower() + "}" if p else ""
    if re.fullmatch(r"\s*:(\w+)\s*", name):
        return "{sql:" + name.strip()[1:].lower() + "}"
    parts = [p.strip().strip("`").lower() for p in re.split(r"\s*\.\s*", name)]
    if parts and HOLE.fullmatch(parts[-1]):
        return parts[-1] if parts[-1].startswith("{") else ""
    parts = [p for p in parts if p and not HOLE.fullmatch(p)]
    key = ".".join(parts[-2:]) if parts else ""
    return "" if key.endswith(("_", ".")) or re.search(r"[{}$]", key) else key


def _strip_sql(sql: str) -> str:
    """Comments and string literals blanked (positions kept, so line numbers hold)."""
    out = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), sql)
    out = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), out, flags=re.S)
    return re.sub(r"'(?:[^'\\]|\\.|'')*'", lambda m: re.sub(r"[^\n]", " ", m.group(0)), out)


def scan_sql(sql: str, file: str, first_line: int = 1, via: str = "sql") -> list[TableUse]:
    text = _strip_sql(sql)
    ctes = {m.group(1).lower() for m in CTE_RE.finditer(text)}
    uses: list[TableUse] = []
    taken: set[int] = set()

    def line_of(pos: int) -> int:
        return first_line + text.count("\n", 0, pos)

    def add(op: str, m: re.Match) -> None:
        name = " ".join(m.group(1).split())
        key = table_key(name)
        if not key or key.split(".")[-1] in NOT_TABLES or key in ctes:
            return
        uses.append(TableUse(op, name, key, file, line_of(m.start(1)), via))
        taken.add(m.start(1))

    for op, rx in WRITE_RES:
        for m in rx.finditer(text):
            add(op, m)
    for m in READ_RE.finditer(text):
        if m.start(1) in taken:
            continue
        nxt = text[m.end(1): m.end(1) + 2].lstrip()
        if nxt.startswith("("):  # a function call (read_files(...), explode(...)), not a table
            continue
        if NOT_TABLE_BEFORE.search(text[max(0, m.start() - 80): m.start()]):
            continue
        add("read", m)
    return uses


def _magic_sql(text: str) -> list[tuple[str, int]]:
    """Databricks notebook %sql cells in a .py notebook: (sql, first line)."""
    cells, cur, start = [], [], 0
    for i, ln in enumerate(text.splitlines(), 1):
        if ln.startswith("# MAGIC %sql"):
            if cur:
                cells.append(("\n".join(cur), start))
            cur, start = [ln[len("# MAGIC %sql"):]], i
        elif ln.startswith("# MAGIC") and cur:
            cur.append(ln[len("# MAGIC"):])
        elif cur:
            cells.append(("\n".join(cur), start))
            cur = []
    if cur:
        cells.append(("\n".join(cur), start))
    return cells


def scan_python(text: str, file: str) -> list[TableUse]:
    mod = Module.parse(text)
    uses: list[TableUse] = []
    funcs = [n for n in ast.walk(mod.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def scope_of(node: ast.AST) -> ast.AST | None:
        inside = [f for f in funcs if f.lineno <= node.lineno <= (f.end_lineno or f.lineno)]
        return min(inside, key=lambda f: (f.end_lineno or f.lineno) - f.lineno) if inside else None

    for node in ast.walk(mod.tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr, args = node.func.attr, node.args
        if attr == "sql" and args:
            for sql in mod.values(args[0], scope_of(node), limit=3):
                uses += scan_sql(sql, file, node.lineno, "spark")
        elif attr in SPARK_READ + SPARK_WRITE and args:
            arg = args[1] if attr in ("forName", "forPath") and len(args) > 1 else args[0]
            if attr == "forPath":
                continue
            for name in mod.values(arg, scope_of(node), limit=3):
                key = table_key(name)
                if key and re.fullmatch(r"[\w$.]+", key):
                    uses.append(TableUse("read" if attr in SPARK_READ else "write", name, key, file, node.lineno, "spark"))
    uses += orm_tables(mod.tree, file)
    for sql, start in _magic_sql(text):
        uses += scan_sql(sql, file, start)
    return list(dict.fromkeys(uses))


def orm_tables(tree: ast.Module, file: str) -> list[TableUse]:
    """Tables an ORM or a migration defines: a SQLAlchemy or SQLModel class's `__tablename__` (with its
    `__table_args__` schema), `Table("name", metadata, ...)`, and Alembic's `op.create_table` (create) and
    `op.drop_table` (delete)."""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            name = schema = None
            for st in node.body:
                if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                    tid, val = st.targets[0].id, st.value
                    if tid == "__tablename__" and isinstance(val, ast.Constant) and isinstance(val.value, str):
                        name = val.value
                    elif tid == "__table_args__":
                        d = val if isinstance(val, ast.Dict) else next(
                            (e for e in getattr(val, "elts", []) if isinstance(e, ast.Dict)), None)
                        for k, v in zip(getattr(d, "keys", []) or [], getattr(d, "values", []) or [], strict=False):
                            if isinstance(k, ast.Constant) and k.value == "schema" and isinstance(v, ast.Constant):
                                schema = str(v.value)
            if name:
                full = f"{schema}.{name}" if schema else name
                out.append(TableUse("create", full, table_key(full), file, node.lineno, "orm"))
        elif isinstance(node, ast.Call):
            fname = ast.unparse(node.func)
            first = node.args[0] if node.args else None
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            schema = next((k.value.value for k in node.keywords if k.arg == "schema" and isinstance(k.value, ast.Constant)), None)
            full = f"{schema}.{first.value}" if schema else first.value
            if fname.split(".")[-1] == "Table" and len(node.args) >= 2:
                out.append(TableUse("create", full, table_key(full), file, node.lineno, "orm"))
            elif fname in ("op.create_table", "alembic.op.create_table"):
                out.append(TableUse("create", full, table_key(full), file, node.lineno, "migration"))
            elif fname in ("op.drop_table", "alembic.op.drop_table"):
                out.append(TableUse("delete", full, table_key(full), file, node.lineno, "migration"))
    return out


def scan_file(path: Path, rel: str) -> list[TableUse]:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    if rel.endswith(".sql"):
        return scan_sql(text, rel)
    if rel.endswith(".py"):
        return scan_python(text, rel)
    return []
