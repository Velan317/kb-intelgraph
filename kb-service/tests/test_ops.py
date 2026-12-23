"""Volume history and rollback, freshness check, audit retention, token expiry, and the job changes that use them."""
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph" / "src"))  # the Settings page checks for intelgraph

from kb import assets, ops_checks  # noqa: E402
from kb.audit_log import HashChainLogger
from kb.settings_store import SettingsStore
from kb.web_settings import register_settings

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)


def _job(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "deploy/databricks/jobs" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_snapshot_keeps_newest_n_and_rollback_republishes_and_keeps_what_it_replaced(tmp_path):
    assert ops_checks.snapshot(tmp_path, "graph.db", 3) is None  # nothing published yet
    for i in range(5):
        (tmp_path / "graph.db").write_text(f"v{i}")
        ops_checks.snapshot(tmp_path, "graph.db", 3, T0 + timedelta(minutes=i))
    kept = ops_checks.versions(tmp_path, "graph.db")
    assert [p.read_text() for p in kept] == ["v4", "v3", "v2"]  # newest first, older pruned
    (tmp_path / "graph.db").write_text("bad")
    ops_checks.restore(tmp_path, kept[2].name)  # v2
    assert (tmp_path / "graph.db").read_text() == "v2" and not list(tmp_path.glob("*.part"))
    assert "bad" in [p.read_text() for p in ops_checks.versions(tmp_path, "graph.db")]  # the replaced file is itself kept
    for bad in ("../graph.db", "graph-20260101T000000Z.db", "nope"):
        try:
            ops_checks.restore(tmp_path, bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_history_is_per_file_and_default_keep_is_ten(tmp_path, monkeypatch):
    (tmp_path / "graph.db").write_text("g")
    (tmp_path / "vectors.db").write_text("v")
    ops_checks.snapshot(tmp_path, "graph.db", 1, T0)
    ops_checks.snapshot(tmp_path, "vectors.db", 1, T0)
    assert [p.name for p in ops_checks.versions(tmp_path, "vectors.db")] == ["vectors-20261208T090000Z.db"]
    assert ops_checks.keep_default() == 10
    monkeypatch.setenv("KB_HISTORY_KEEP", "4")
    assert ops_checks.keep_default() == 4


def test_cli_lists_and_restores(tmp_path, capsys):
    (tmp_path / "graph.db").write_text("old")
    ops_checks.snapshot(tmp_path, "graph.db", 5, T0)
    (tmp_path / "graph.db").write_text("new")
    assert ops_checks.main(["--volume", str(tmp_path), "--restore", ""]) == 0
    assert json.loads(capsys.readouterr().out)["graph.db"] == ["graph-20261208T090000Z.db"]
    assert ops_checks.main(["--volume", str(tmp_path), "--restore", "graph-20261208T090000Z.db"]) == 0
    assert (tmp_path / "graph.db").read_text() == "old"


def test_stale_check_flags_missing_and_old_graph(tmp_path, capsys):
    assert ops_checks.main(["--volume", str(tmp_path)]) == 1
    assert "not published" in capsys.readouterr().out
    g = tmp_path / "graph.db"
    g.write_text("x")
    assert ops_checks.main(["--volume", str(tmp_path), "--max-age-hours", "3"]) == 0
    old = time.time() - 5 * 3600
    os.utime(g, (old, old))
    assert ops_checks.main(["--volume", str(tmp_path), "--max-age-hours", "3"]) == 1
    assert "5.0 hours old" in capsys.readouterr().out


def _audit(dirp: Path, name: str, tamper=False):
    log = HashChainLogger(dirp / name)
    log.append({"event": "kb_layer_read", "decision": "allow"})
    log.append({"event": "kb_layer_read", "decision": "allow"})
    if tamper:
        p = dirp / name
        p.write_text(p.read_text().replace("allow", "deny", 1))


def test_audit_retention_moves_only_old_verified_files(tmp_path, capsys):
    _audit(tmp_path, "kb-service-audit-20250101.jsonl")
    _audit(tmp_path, "kb-service-audit-20250102.jsonl", tamper=True)
    _audit(tmp_path, "kb-service-audit-20261201.jsonl")  # recent
    out = ops_checks.archive_audit(tmp_path, 365, T0)
    assert out == {"moved": ["kb-service-audit-20250101.jsonl"], "refused": ["kb-service-audit-20250102.jsonl"]}
    assert (tmp_path / "archive" / "kb-service-audit-20250101.jsonl").exists()
    assert (tmp_path / "kb-service-audit-20250102.jsonl").exists() and (tmp_path / "kb-service-audit-20261201.jsonl").exists()
    assert ops_checks.main(["--archive-audit", str(tmp_path)]) == 1  # the refused one is still there: an alert
    assert "refused" in capsys.readouterr().out


def test_retention_below_thirty_days_is_refused(tmp_path):
    try:
        ops_checks.archive_audit(tmp_path, 29)
        raise AssertionError("accepted")
    except ValueError:
        pass
    try:
        ops_checks.main(["--archive-audit", str(tmp_path), "--retention-days", "10"])
        raise AssertionError("accepted")
    except SystemExit as e:
        assert e.code == 2


def test_audit_alerts_reads_the_apps_uploaded_names(tmp_path, capsys):
    assert ops_checks.main(["--audit-alerts", str(tmp_path)]) == 1  # no files: fail closed
    capsys.readouterr()
    _audit(tmp_path, "kb-service-audit-20261208.jsonl")
    assert ops_checks.main(["--audit-alerts", str(tmp_path), "--window-min", "100000000"]) == 0
    assert "broken_chains" in capsys.readouterr().out
    _audit(tmp_path, "kb-service-audit-20261207.jsonl", tamper=True)
    assert ops_checks.main(["--audit-alerts", str(tmp_path), "--window-min", "100000000"]) == 1  # a broken chain alerts


def test_token_status_warns_under_fourteen_days_after_expiry_and_after_a_rejected_test():
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    ok = ops_checks.token_status({"saved_at": "x", "expires": "2027-03-01"}, now)
    assert ok["days_left"] == 83 and ok["warning"] == ""
    assert "5 days" in ops_checks.token_status({"expires": "2026-12-13"}, now)["warning"]
    assert "expired on" in ops_checks.token_status({"expires": "2026-12-01"}, now)["warning"]
    assert ops_checks.token_status({}, now)["days_left"] is None and ops_checks.token_status({}, now)["warning"] == ""
    assert "rejected" in ops_checks.token_status({}, now, auth_failed=True)["warning"]
    assert "unreadable" in ops_checks.token_status({"expires": "garbage"}, now)["warning"]


ADMIN = {"X-Forwarded-Email": "Admin@X", "X-KB-Console": "1"}
AT = {"url": "https://acme.atlassian.net", "email": "bot@acme.com", "token": "ATOK-secret-1234"}


def _page(tmp_path, handler=None):
    cfg = SimpleNamespace(data=tmp_path / "data")
    cfg.data.mkdir()
    app = FastAPI()
    register_settings(app, cfg, HashChainLogger(tmp_path / "a.jsonl"),
                      client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler or (lambda r: httpx.Response(200, json={}))), timeout=10))
    return TestClient(app)


def test_settings_page_records_token_expiry_and_warns(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_ADMINS", "admin@x")
    c = _page(tmp_path)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    assert c.put("/settings/api/sources/atlassian", json={**AT, "token_expires": "not a date"}, headers=ADMIN).status_code == 400
    assert c.put("/settings/api/sources/atlassian", json={**AT, "token_expires": tomorrow}, headers=ADMIN).status_code == 200
    t = c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["token"]
    assert t["days_left"] == 3 and "3 days" in t["warning"] and t["saved_at"] and t["expires"] == tomorrow
    assert "ATOK" not in c.get("/settings/api/state", headers=ADMIN).text
    # saving again without a new token and without touching the field keeps it; a new token without a date clears the old date
    assert c.put("/settings/api/sources/atlassian", json={**AT, "token": "", "token_expires": tomorrow}, headers=ADMIN).status_code == 200
    assert c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["token"]["expires"] == tomorrow
    assert c.put("/settings/api/sources/atlassian", json=AT, headers=ADMIN).status_code == 200
    t = c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["token"]
    assert t["expires"] is None and t["warning"] == ""
    c.delete("/settings/api/sources/atlassian", headers=ADMIN)
    assert "token" not in c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]


def test_settings_page_warns_when_atlassian_rejected_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_ADMINS", "admin@x")
    c = _page(tmp_path, lambda r: httpx.Response(401))
    c.put("/settings/api/sources/atlassian", json=AT, headers=ADMIN)
    c.put("/settings/api/sources/confluence", json={"spaces": ["ENG"]}, headers=ADMIN)
    c.post("/settings/api/test/confluence", headers=ADMIN)
    assert "rejected" in c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["token"]["warning"]


def test_expiry_meta_round_trips_through_the_store(tmp_path):
    store = SettingsStore(tmp_path / "s")
    ops_checks.write_meta(store, {"expires": (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()})
    assert "expires in" in ops_checks.token_status(ops_checks.read_meta(store))["warning"]


def test_pre_embed_without_a_token_skips_cleanly_and_other_secret_errors_still_fail(monkeypatch, capsys):
    from databricks.sdk.errors import NotFound, PermissionDenied
    job = _job("precompute")
    monkeypatch.delenv("KB_PREEMBED_TOKEN", raising=False)
    boom = []

    def get(scope, key):
        raise boom[0]
    monkeypatch.setattr(assets, "_client", lambda: SimpleNamespace(dbutils=SimpleNamespace(secrets=SimpleNamespace(get=get))))
    monkeypatch.setattr(job.assets, "_client", assets._client)
    monkeypatch.setattr(sys, "argv", ["precompute.py", "--volume", "/Volumes/c/s/v", "--secret-scope", "kb-service"])
    boom.append(NotFound("no such secret"))
    assert job.main() == 0
    assert "skipped: no KB_PREEMBED_TOKEN" in capsys.readouterr().out
    boom[0] = ValueError("IllegalArgumentException: Secret does not exist with scope: s and key: KB_PREEMBED_TOKEN")  # the job runtime's own error
    assert job.main() == 0 and "skipped: no KB_PREEMBED_TOKEN" in capsys.readouterr().out
    boom[0] = PermissionDenied("no READ")
    try:
        job.main()
        raise AssertionError("a permission error must fail the task")
    except PermissionDenied:
        pass


def test_graph_job_keeps_previous_graph_before_overwriting_and_stops_if_it_cannot(monkeypatch, tmp_path):
    job = _job("build_graph")
    vol = tmp_path / "vol"
    vol.mkdir()
    (vol / "graph.db").write_text("published")
    monkeypatch.setattr(job.assets, "pull", lambda volume, name, local: False)
    monkeypatch.setattr(job.assets, "pull_dir", lambda *a: 0)  # no model files on the volume
    pushed = []
    monkeypatch.setattr(job.assets, "push", lambda *a: pushed.append(a))
    import sqlite3
    import subprocess

    def run(cmd):
        sqlite3.connect(cmd[cmd.index("--db") + 1]).close()
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["build_graph.py", "--config", "c.toml", "--volume", str(vol), "--keep", "2"])
    assert job.main() == 0 and pushed
    assert [p.read_text() for p in ops_checks.versions(vol, "graph.db")] == ["published"]
    pushed.clear()
    monkeypatch.setattr(ops_checks.shutil, "copyfile", lambda *a: (_ for _ in ()).throw(OSError("read-only")))
    assert job.main() == 1 and not pushed  # nothing overwritten when the copy fails


def test_bundle_is_valid_dev_is_unchanged_and_prod_needs_its_variables():
    doc = yaml.safe_load((ROOT / "deploy/databricks/databricks.yml").read_text())
    env = {e["name"]: e for e in doc["resources"]["apps"]["kb_service"]["config"]["env"]}
    assert {"KB_RATE_AGENT_PER_MIN", "KB_RATE_USER_PER_MIN", "KB_CONTEXT_MAX_AGE_SEC"} <= set(env)
    assert "KB_AGENT_KEYS" not in env and "KB_CONTEXT_KEY" not in env  # dev has no secret for them
    # dev must give the prod-only variable a value, or `bundle validate -t dev` fails (seen on a real workspace)
    assert doc["targets"]["dev"] == {"mode": "development", "default": True, "variables": {"run_as_sp": "not-used-in-dev"}}
    assert "shared_read" not in doc["variables"] and "KB_SHARED_READ" not in env  # one stored key for everyone: never deployed
    assert doc["targets"]["prod"]["mode"] == "production" and "default" not in doc["variables"]["run_as_sp"]
    assert doc["variables"]["alert_emails"]["default"] == []
    ops = doc["resources"]["jobs"]["kb_ops"]
    assert {t["task_key"] for t in ops["tasks"]} == {"graph_fresh", "audit_alerts", "audit_retention"}
    assert doc["resources"]["jobs"]["kb_refresh"]["email_notifications"]["on_failure"] == "${var.alert_emails}"


def test_a_graph_with_content_is_never_kept_restored_or_served(tmp_path, monkeypatch):
    import shutil
    import subprocess

    from intelgraph.store import Store
    from kb import service

    def graph(path, body):  # a graph from before map only (body kept) or a map-only one
        s = Store(path, content=True)
        s.add_node("conf:1", "page", "Title", text="Title\nSECRETBODY" if body else "Title", acl="confluence:A", page_id="1")
        s.commit()
        s.close()
    vol, content = tmp_path / "vol", tmp_path / "content.db"
    (vol / "history").mkdir(parents=True)
    graph(content, True)
    shutil.copyfile(content, vol / "history" / "graph-20260101T000000Z.db")
    graph(vol / "graph.db", False)
    assert ops_checks.stores_content(content) and not ops_checks.stores_content(vol / "graph.db")
    assert ops_checks.main(["--volume", str(vol), "--restore", "graph-20260101T000000Z.db"]) == 1  # rollback refuses it
    assert not ops_checks.stores_content(vol / "graph.db") and len(ops_checks.versions(vol, "graph.db")) == 1

    job = _job("build_graph")  # the first map-only build over a published graph with content: no copy into history/
    shutil.copyfile(content, vol / "graph.db")
    monkeypatch.setattr(job.assets, "pull", lambda volume, name, local: name == "graph.db" and bool(shutil.copyfile(content, local)))
    monkeypatch.setattr(job.assets, "pull_dir", lambda *a: 0)
    monkeypatch.setattr(job.assets, "push", lambda *a: None)
    monkeypatch.setattr(subprocess, "run", lambda cmd: SimpleNamespace(returncode=0))
    monkeypatch.setattr(sys, "argv", ["build_graph.py", "--config", "c.toml", "--volume", str(vol)])
    assert job.main() == 0 and [p.name for p in ops_checks.versions(vol, "graph.db")] == ["graph-20260101T000000Z.db"]

    monkeypatch.setattr(service, "REFUSED", {})  # a deployed app does not take it: no graph, and health says why
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    monkeypatch.setattr(assets, "pull", lambda volume, name, local: bool(shutil.copyfile(content, local)) or True)
    env = {"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path / "app"), "KB_AGENT_PRINCIPALS": json.dumps({"sp@x": "intake-agent"})}
    (tmp_path / "app").mkdir()
    assert service._pull_graph(service.Config({**env, "KB_ASSET_VOLUME": "/Volumes/c/s/v"})) is False
    assert not list((tmp_path / "app").glob("graph*"))
    with TestClient(service.create_app(service.Config(env), fetch=lambda *a: None)) as c:  # no volume here: no refresher
        h = c.get("/api/health").json()
        assert h["graph"] is False and "only the map may be stored" in h["graph_refused"]
        assert c.get("/map/api/graph", headers={"X-Forwarded-Email": "me@x"}).json()["detail"] == "no graph published yet"
    graph(tmp_path / "map.db", False)
    monkeypatch.setattr(assets, "pull", lambda volume, name, local: bool(shutil.copyfile(tmp_path / "map.db", local)) or True)
    assert service._pull_graph(service.Config({**env, "KB_ASSET_VOLUME": "/Volumes/c/s/v"})) and not service.REFUSED
    assert (tmp_path / "app" / "graph.db").exists()
