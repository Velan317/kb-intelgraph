"""kb.purge: dry run by default, --apply removes only what belongs to the page or user, audit log untouched."""
import hashlib
import sqlite3
import sys
from pathlib import Path

from kb import purge
from kb.audit_log import HashChainLogger
from kb.memory import MemoryStore, _owner

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))


def name(user):
    return hashlib.sha256(user.encode()).hexdigest()[:32] + ".json"


def make_data(tmp_path):
    for sub in ("tokens", "console-tokens"):
        (tmp_path / sub).mkdir()
        for u in ("me@x", "other@x"):
            (tmp_path / sub / name(u)).write_text("{}")
    db = sqlite3.connect(tmp_path / "vectors.db")
    db.executescript("CREATE TABLE vec (key BLOB PRIMARY KEY, model TEXT, v BLOB); CREATE TABLE passage (key BLOB, page TEXT, PRIMARY KEY (key, page));")
    db.executemany("INSERT INTO vec VALUES (?, 'm', x'00')", [(b"a",), (b"shared",), (b"b",)])
    db.executemany("INSERT INTO passage VALUES (?, ?)", [(b"a", "7"), (b"shared", "7"), (b"shared", "8"), (b"b", "8")])
    db.commit()
    db.close()
    from intelgraph.store import Store
    s = Store(tmp_path / "graph.db")
    s.add_node("conf:7", "page", "Seven", text="secret words")
    s.add_node("conf:8", "page", "Eight", text="other")
    s.add_edge("conf:7", "conf:8", "links")
    s.commit()
    s.close()
    mem = tmp_path / "memory.db"
    m = MemoryStore(str(mem))
    for who in ("me@x", "other@x"):
        m._db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?)", (who, _owner("requirement-agent", who), "t", "q", "a", "ok", "[]", "[]", "hash"))
    m._db.commit()
    return mem


def count(path, sql):
    db = sqlite3.connect(path)
    try:
        return db.execute(sql).fetchone()[0]
    finally:
        db.close()


def test_dry_run_changes_nothing(tmp_path, capsys):
    mem = make_data(tmp_path)
    snap = lambda: {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and not p.name.endswith(("-shm", "-wal"))}  # noqa: E731
    before = snap()  # a read-only open of a WAL database may add empty -shm/-wal sidecar files: they hold no data
    assert purge.main(["--data", str(tmp_path), "--page", "7"]) == 0
    assert purge.main(["--data", str(tmp_path), "--user", "me@x", "--memory", str(mem)]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "would remove" in out and "me@x" not in out  # the identity is never echoed
    assert before == snap()


def test_apply_page_removes_only_that_page(tmp_path):
    make_data(tmp_path)
    assert purge.main(["--data", str(tmp_path), "--page", "7", "--apply"]) == 0
    v = tmp_path / "vectors.db"
    assert count(v, "SELECT count(*) FROM passage WHERE page='7'") == 0
    assert count(v, "SELECT count(*) FROM vec") == 2  # "a" went; "shared" stays for page 8
    assert count(tmp_path / "graph.db", "SELECT count(*) FROM nodes WHERE id='conf:7'") == 0
    assert count(tmp_path / "graph.db", "SELECT count(*) FROM nodes WHERE id='conf:8'") == 1
    assert count(tmp_path / "graph.db", "SELECT count(*) FROM edges") == 0
    assert count(tmp_path / "graph.db", "SELECT count(*) FROM nodes_fts WHERE nodes_fts MATCH 'secret'") == 0


def test_apply_user_removes_tokens_and_memory_of_that_user_only(tmp_path):
    mem = make_data(tmp_path)
    log = HashChainLogger(tmp_path / "audit.jsonl")
    log.append({"event": "kb_console_ask", "caller": "x"})
    audit_before = (tmp_path / "audit.jsonl").read_bytes()
    assert purge.main(["--data", str(tmp_path), "--user", "me@x", "--memory", str(mem), "--apply"]) == 0
    for sub in ("tokens", "console-tokens"):
        assert not (tmp_path / sub / name("me@x")).exists() and (tmp_path / sub / name("other@x")).exists()
    assert count(mem, "SELECT count(*) FROM episodes") == 1
    assert (tmp_path / "audit.jsonl").read_bytes() == audit_before
    log.verify()


def test_missing_stores_are_reported_not_invented(tmp_path, capsys):
    assert purge.main(["--data", str(tmp_path), "--page", "7", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "vector file: not found" in out and "graph file: not found" in out and "nothing found" in out
