"""The state file (verdicts, change history) is published and versioned with the graph; each app start has its own audit file."""
import importlib.util
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph" / "src"))

from intelgraph.store import Store, state_path  # noqa: E402
from kb import assets, ops_checks, service  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)


def _job():
    spec = importlib.util.spec_from_file_location("build_graph", ROOT / "deploy/databricks/jobs/build_graph.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_volume(monkeypatch, vol: Path):
    def pull(volume, name, local):
        if not (vol / name).exists():
            return False
        shutil.copyfile(vol / name, local)
        return True
    monkeypatch.setattr(assets, "pull", pull)
    monkeypatch.setattr(assets, "pull_dir", lambda volume, name, local: 0)  # no model files on this volume
    monkeypatch.setattr(assets, "push", lambda local, volume, name: shutil.copyfile(local, vol / name))


def _fake_build(monkeypatch, job, seen: list):
    """Stands in for the intelgraph subprocess: opens the graph the way intelgraph does (state file beside it)."""
    def run(cmd, **kw):
        db = Path(cmd[cmd.index("--db") + 1])
        store = Store(db)
        seen.append(([f["by"] for f in store.feedback()], store.db.execute("SELECT count(*) FROM st.snap_nodes").fetchone()[0]))
        n = len(seen)
        store.db.execute("INSERT OR REPLACE INTO st.snap_nodes VALUES (?, 'page', 'p')", (f"n{n}",))
        store.add_feedback(f"a{n}", "b", "rel", "confirm", f"reviewer{n}", "2026-12-08T00:00:00+00:00")
        store.commit()  # left open on purpose: the job must still publish one complete file
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(job.subprocess, "run", run)


def test_state_file_is_pulled_used_published_and_versioned(tmp_path, monkeypatch):
    vol = tmp_path / "vol"
    vol.mkdir()
    _fake_volume(monkeypatch, vol)
    job, seen = _job(), []
    _fake_build(monkeypatch, job, seen)
    args = ["x", "--config", "c.toml", "--volume", str(vol), "--keep", "5"]
    monkeypatch.setattr(sys, "argv", args)
    assert job.main() == 0  # first run: nothing published, nothing pulled, works as before
    assert seen == [([], 0)] and not (vol / "history").exists()  # nothing to copy to history yet
    assert (vol / "graph.state.db").exists()
    assert job.main() == 0  # next run: the earlier verdict and snapshot reach the build
    assert seen[1] == (["reviewer1"], 1)
    assert [p.name[:12] for p in (vol / "history").glob("graph.state-*")] == ["graph.state-"]
    # the published file alone (no -wal/-shm beside it) holds everything
    probe = tmp_path / "probe"
    probe.mkdir()
    shutil.copyfile(vol / "graph.state.db", probe / "graph.state.db")
    shutil.copyfile(vol / "graph.db", probe / "graph.db")
    s = Store(probe / "graph.db")
    assert sorted(f["by"] for f in s.feedback()) == ["reviewer1", "reviewer2"]
    assert state_path(probe / "graph.db").exists()


def test_state_snapshot_failure_leaves_published_files_alone(tmp_path, monkeypatch):
    vol = tmp_path / "vol"
    vol.mkdir()
    _fake_volume(monkeypatch, vol)
    job = _job()
    _fake_build(monkeypatch, job, [])
    monkeypatch.setattr(sys, "argv", ["x", "--config", "c", "--volume", str(vol)])
    assert job.main() == 0
    before = (vol / "graph.state.db").read_bytes()
    real = ops_checks.snapshot
    monkeypatch.setattr(ops_checks, "snapshot", lambda v, n, *a: (_ for _ in ()).throw(OSError("full")) if n == "graph.state.db" else real(v, n, *a))
    assert job.main() == 1
    assert (vol / "graph.state.db").read_bytes() == before


def test_rollback_restores_the_pair_or_graph_only(tmp_path, capsys):
    for i in range(2):
        (tmp_path / "graph.db").write_text(f"g{i}")
        (tmp_path / "graph.state.db").write_text(f"s{i}")
        ops_checks.snapshot(tmp_path, "graph.db", 5, T0 + timedelta(minutes=i))
        ops_checks.snapshot(tmp_path, "graph.state.db", 5, T0 + timedelta(minutes=i))
    (tmp_path / "graph.db").write_text("bad")
    (tmp_path / "graph.state.db").write_text("bad")
    assert [p.name for p in ops_checks.versions(tmp_path, "graph.db")] == ["graph-20261208T090100Z.db", "graph-20261208T090000Z.db"]
    assert ops_checks.main(["--volume", str(tmp_path), "--restore", "graph-20261208T090000Z.db"]) == 0
    assert (tmp_path / "graph.db").read_text() == "g0" and (tmp_path / "graph.state.db").read_text() == "s0"
    assert "published graph.state.db" in capsys.readouterr().out
    # a graph version with no state file of the same build: graph only, and it says so
    (tmp_path / "history" / "graph.state-20261208T090100Z.db").unlink()
    ops_checks.main(["--volume", str(tmp_path), "--restore", "graph-20261208T090100Z.db"])
    assert (tmp_path / "graph.db").read_text() == "g1" and (tmp_path / "graph.state.db").read_text() == "s0"
    assert "graph only" in capsys.readouterr().out
    assert (tmp_path / "graph.state.db").exists() and not list(tmp_path.glob("*.part"))


def test_each_app_start_gets_its_own_audit_file_and_both_verify(tmp_path, monkeypatch):
    vol = tmp_path / "vol"
    (vol / "audit").mkdir(parents=True)
    monkeypatch.setattr(assets, "push", lambda local, volume, name: shutil.copyfile(local, vol / name))
    cfg = SimpleNamespace(volume="v", audit_volume="", app="kb-service")
    for start in ("20261208-090000-aaaaaa", "20261208-100000-bbbbbb"):  # two starts on one day
        local = tmp_path / f"local-{start}" / f"audit-{start}.jsonl"
        local.parent.mkdir()
        log = HashChainLogger(local)
        log.append({"event": "kb_layer_read", "decision": "allow"})
        service._push_audit(cfg, local)
    names = sorted(p.name for p in (vol / "audit").iterdir())
    assert names == ["kb-service-audit-20261208-090000-aaaaaa.jsonl", "kb-service-audit-20261208-100000-bbbbbb.jsonl"]
    for p in (vol / "audit").iterdir():
        HashChainLogger(p).verify()
        assert len(p.read_text().splitlines()) == 1  # neither start replaced the other's events


def test_alerts_and_retention_handle_old_and_new_audit_names(tmp_path):
    def mk(name, tamper=False):
        log = HashChainLogger(tmp_path / name)
        log.append({"event": "kb_layer_read", "decision": "allow"})
        if tamper:
            (tmp_path / name).write_text((tmp_path / name).read_text().replace("allow", "deny", 1))
    mk("kb-service-audit-20250101.jsonl")  # old style
    mk("kb-service-audit-20250101-090000-aaaaaa.jsonl")  # same day, new style
    mk("kb-service-audit-20250101-100000-bbbbbb.jsonl", tamper=True)
    mk("kb-service-audit-20261207-090000-cccccc.jsonl")  # recent
    assert ops_checks.main(["--audit-alerts", str(tmp_path), "--window-min", "100000000"]) == 1  # the damaged one is seen
    out = ops_checks.archive_audit(tmp_path, 365, T0)
    assert out == {"moved": ["kb-service-audit-20250101-090000-aaaaaa.jsonl", "kb-service-audit-20250101.jsonl"],
                   "refused": ["kb-service-audit-20250101-100000-bbbbbb.jsonl"]}
    assert (tmp_path / "kb-service-audit-20261207-090000-cccccc.jsonl").exists()
