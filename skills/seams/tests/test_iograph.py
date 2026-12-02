"""iograph: contracts and glossary in a scratch repo: a seam from a shared input, one format from different inputs,
a wrapper not counted, a misnamed parameter, a function with no contract, and the hook's notes."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import iograph  # noqa: E402

GLOSSARY = """source: the database read (generic)
session: runs SQL (generic)
connection type: UC's type (not: engine)
engine: the database software (generic)
size rows: per table rows and bytes
schema document: schema.yaml
raw document: a collector's output
bronze: the tables Lakeflow Connect writes
"""
CAT = '''def sizes(read, engine):
    return read(None)


def wrap(read, engine):
    return sizes(read, engine)


def convert(raw):
    return {}


def extra(x):
    return x
'''
SIZING = '''def main(conn, engine):
    return []
'''
EVIDENCE = '''def bronze_schema(session, bronze):
    return {}


def plan(session, engine):
    return {}
'''


def repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "cat.py").write_text(CAT)
    (tmp_path / "pkg" / "ev.py").write_text(EVIDENCE)
    (tmp_path / "size.py").write_text(SIZING)
    (tmp_path / "glossary.txt").write_text(GLOSSARY)
    (tmp_path / "contracts.txt").write_text(
        "pkg.cat.sizes: the size rows | engine, [source] -> size rows\n"
        "pkg.cat.wrap: sizes() another way | engine, [source] -> size rows\n"
        "pkg.cat.convert: the schema document | raw document -> schema document\n"
        "size.py:main: the size rows again | engine, [source] -> size rows\n"
        "pkg.ev.bronze_schema: the schema document from bronze | session, bronze -> schema document\n"
        "pkg.ev.plan: a plan | session, connection type -> -\n"
        "this line has no bar\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_report(tmp_path):
    out = iograph.report(repo(tmp_path))
    assert "this line has no bar" in out                                       # not fn: sentence | in -> out
    assert "**seam: pkg.cat.sizes and size.py:main from source**" in out       # the same outside read
    assert "pkg.cat.wrap" not in out.split("`size rows`")[1].split("taken by")[0]   # a wrapper isn't a maker
    assert "`schema document`: made by" in out                                 # different inputs: no seam
    assert "pkg.ev.plan(engine): it takes 'connection type'" in out            # the glossary says it isn't engine
    assert "pkg/cat.py:extra" in out                                           # no contract


def test_hook_notes(tmp_path):
    root = repo(tmp_path)
    p = root / "pkg" / "ev.py"
    text = EVIDENCE + "\n\ndef added(x):\n    return x\n"
    note = iograph.hook_notes(root, p, text, EVIDENCE)
    assert "plan(engine)" in note and "ev.py:added has no contract" in note
    assert iograph.hook_notes(root, root / "elsewhere.py", "def f(): pass\n", "") == ""   # no contracts there
