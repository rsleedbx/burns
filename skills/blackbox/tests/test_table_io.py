# Vendored copy of shared unit 'table_io': edit the master, then run `reuse.py vendor sync` (any other edit shows as drift).
"""Offline tests for the shared table_io unit (pyvalue and table_io)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import table_io  # noqa: E402
from pyvalue import Module  # noqa: E402

def test_pyvalue_follows_names_concatenation_and_params() -> None:
    mod = Module.parse(
        'CAT = dbutils.widgets.get("catalog")\nBRONZE = CAT + ".bronze"\nT = f"{BRONZE}.raw_x"\n'
        'ENV = os.environ.get("MODE", "dev")\ndef f():\n    q = "SELECT * FROM " + T\n    return spark.sql(q)\n')
    fn = mod.tree.body[-1]
    call = fn.body[-1].value
    assert mod.values(call.args[0], fn) == ["SELECT * FROM {param:catalog}.bronze.raw_x"]
    assert mod.values(ast.parse("ENV").body[0].value) == ["dev"]
    assert mod.params == {"catalog": ""} and mod.env == {"MODE": "dev"}


def test_table_io_reads_writes_and_skips_ctes_and_keywords() -> None:
    sql = ("USE CATALOG IDENTIFIER(:catalog_name);\n"
           "WITH active AS (SELECT * FROM bronze.raw_log l WHERE x IS DISTINCT FROM y)\n"
           "MERGE INTO account.events AS t USING active a ON t.id = a.id\n"
           "WHEN MATCHED THEN UPDATE SET *;\n-- FROM not_a_table\nCREATE TABLE IF NOT EXISTS gold.out USING delta AS "
           "SELECT EXTRACT(DAY FROM ts) FROM `cat`.silver.s JOIN ${var.c}.bronze.d ON 1=1")
    got = {(u.op, u.key) for u in table_io.scan_sql(sql, "x.sql")}
    assert got == {("read", "bronze.raw_log"), ("write", "account.events"), ("create", "gold.out"),
                   ("read", "silver.s"), ("read", "bronze.d")}
    assert table_io.table_key("app_ingestion.{param:allowlist}") == "{param:allowlist}"
    py = 'T = "cat.bronze.raw_y"\ndf = spark.table(T)\ndf.write.saveAsTable("cat.gold.z")\n'
    assert {(u.op, u.key) for u in table_io.scan_python(py, "n.py")} == {("read", "bronze.raw_y"), ("write", "gold.z")}


def test_sql_parameter_tables_get_a_placeholder_key() -> None:
    assert table_io.table_key("IDENTIFIER(:orders_table_fqn)") == "{sql:orders_table_fqn}"
    assert table_io.table_key("IDENTIFIER(:catalog_name || '.bronze.raw_x')") == "bronze.raw_x"
    assert table_io.table_key(":target") == "{sql:target}"
    got = {(u.op, u.key) for u in table_io.scan_sql("MERGE INTO IDENTIFIER(:out) t USING s ON 1=1", "x.sql")}
    assert ("write", "{sql:out}") in got


def test_pyvalue_sees_the_outer_function_from_a_closure() -> None:
    src = "\n".join([
        'BASE = "https://api.zoom.us/v2"',
        "def call(method, path):",
        '    url = f"{BASE}{path}"',
        "    def _do():",
        "        return requests.request(method=method, url=url)",
        "    return _do()",
    ])
    mod = Module.parse(src)
    call = next(n for n in ast.walk(mod.tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "requests.request")
    url = next(k.value for k in call.keywords if k.arg == "url")
    assert mod.values(url, mod.scopes_at(call.lineno)) == ["https://api.zoom.us/v2{path}"]
    assert mod.values(url, mod.scopes_at(call.lineno)[0]) == ["{url}"]  # the closure alone doesn't know url


def test_orm_and_migration_tables() -> None:
    src = "\n".join([
        "class CrawlHistory(Base):",
        '    __tablename__ = "crawl_history"',
        '    __table_args__ = {"schema": "crawler"}',
        't = Table("asset_health_metrics", metadata)',
        "def upgrade():",
        '    op.create_table("crawl_dead_letter", sa.Column("id"))',
        '    op.drop_table("old_thing")',
    ])
    got = {(u.op, u.key, u.via) for u in table_io.scan_python(src, "m.py")}
    assert got == {("create", "crawler.crawl_history", "orm"), ("create", "asset_health_metrics", "orm"),
                   ("create", "crawl_dead_letter", "migration"), ("delete", "old_thing", "migration")}


def test_pyvalue_paths_collections_comprehensions_and_loop_variables() -> None:
    src = (
        "import os\nfrom pathlib import Path\n"
        "FILES = ['skills/zb/scripts/' + f for f in ('silver.py', 'helpers.py')]\n"
        "HERE = 'skills/fanin/scripts'\n"
        "def f():\n"
        "    for f in FILES:\n"
        "        use(f)\n"
        "    run(os.path.join(HERE, 'compare.py'))\n"
        "    run(Path(HERE) / 'round.sh')\n"
        "    run(('a.sh', 'b.sh'))\n")
    mod = Module.parse(src)
    fn = next(n for n in ast.walk(mod.tree) if isinstance(n, ast.FunctionDef))
    calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call) and ast.unparse(c.func) in ("use", "run")]
    got = [mod.values(c.args[0], scope=fn) for c in calls]
    use = next(c for c in calls if ast.unparse(c.func) == "use")
    assert mod.values(use.args[0], scope=fn) == ["skills/zb/scripts/silver.py", "skills/zb/scripts/helpers.py"]  # loop var
    assert ["skills/fanin/scripts/compare.py"] in got and ["skills/fanin/scripts/round.sh"] in got
    assert ["a.sh", "b.sh"] in got                                                        # a tuple's elements
