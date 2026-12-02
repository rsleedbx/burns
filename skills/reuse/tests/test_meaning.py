"""meaning: neighbours by vectors (the endpoint stubbed): cached once, ranked, own file and tests left out, nothing
while a repo isn't filled, and the endpoint's absence is no error."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import meaning  # noqa: E402
import reuse_index as ri  # noqa: E402

WORDS = ["checksum", "pipeline", "connect", "size"]


def fake_vec(text: str) -> list[float]:
    """A vector per topic word the text holds: texts about the same thing point the same way."""
    return [float(text.count(w)) + 0.01 for w in WORDS]


def setup(tmp_path, monkeypatch, calls):
    monkeypatch.setattr(ri, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(meaning, "DB", tmp_path / "cache" / "m.sqlite")
    monkeypatch.setattr(meaning, "DOWN", tmp_path / "cache" / "down.json")
    monkeypatch.setattr(meaning, "config", lambda: {"enabled": True, "endpoint": "e", "profiles": ["p"]})

    def call(texts):
        calls.append(len(texts))
        return [fake_vec(t) for t in texts]
    monkeypatch.setattr(meaning, "call", call)
    files = {"a.py": "def digest(t):\n    # checksum checksum\n    return 1\n",
             "b.py": "def connect(h):\n    # connect connect\n    return 2\n",
             "tests/test_x.py": "def test_digest():\n    # checksum checksum checksum\n    pass\n"}
    rows = []
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        rows.append({"root": str(tmp_path), "path": rel, "name": text.split("(")[0][4:], "line": 1, "lines": 3, "doc": ""})
    return rows


def test_nearest_by_meaning_cached_once(tmp_path, monkeypatch):
    calls = []
    rows = setup(tmp_path, monkeypatch, calls)
    meaning._lines.cache_clear()
    got = meaning.near("row_sum", "def row_sum(x):\n    # checksum of rows\n", "new.py", tmp_path, rows=rows, wait=True)
    assert [r["name"] for _, r in got] == ["digest", "connect"]        # the checksum first; tests left out
    n = len(calls)
    meaning.near("row_sum", "def row_sum(x):\n    # checksum of rows\n", "new.py", tmp_path, rows=rows, wait=True)
    assert len(calls) == n                                               # every vector cached now
    assert meaning.near("digest", "x", "a.py", tmp_path, rows=rows, wait=True)[0][1]["path"] == "b.py"   # own file out


def test_not_filled_or_no_endpoint_is_nothing(tmp_path, monkeypatch):
    calls = []
    rows = setup(tmp_path, monkeypatch, calls)
    started = []
    monkeypatch.setattr(meaning, "_fill_later", lambda root: started.append(root))
    assert meaning.near("f", "def f():\n    checksum\n", "new.py", tmp_path, rows=rows) == []   # not filled: later
    assert started == [tmp_path] and calls == []
    monkeypatch.setattr(meaning, "call", lambda texts: None)                                   # endpoint down
    assert meaning.near("f", "def f():\n    checksum\n", "new.py", tmp_path, rows=rows, wait=True) == []
