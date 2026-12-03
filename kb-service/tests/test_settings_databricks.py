"""Settings on Databricks: secrets scope store, refresh job trigger, build job config. Fake clients only, never a real workspace."""
import base64
import importlib.util
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from intelgraph.config import load as load_toml

from kb.settings_store import SettingsStore, clean_source
from test_settings import ADMIN, AT, GH, Env, clean_env  # noqa: F401  (clean_env is an autouse fixture)

class NotFound(Exception):
    pass


class FakeSecrets:
    def __init__(self):
        self.data: dict = {}
        self.calls: list = []

    def put_secret(self, scope, key, *, bytes_value=None, string_value=None):
        self.calls.append(("put", scope, key))
        self.data[(scope, key)] = string_value

    def get_secret(self, scope, key):
        from databricks.sdk.errors import NotFound as RealNotFound
        if (scope, key) not in self.data:
            raise RealNotFound("missing")
        return SimpleNamespace(key=key, value=base64.b64encode(self.data[(scope, key)].encode()).decode())

    def delete_secret(self, scope, key):
        from databricks.sdk.errors import NotFound as RealNotFound
        if self.data.pop((scope, key), None) is None:
            raise RealNotFound("missing")


def test_databricks_store_uses_secret_keys_and_decodes_base64(tmp_path):
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    store = SettingsStore(tmp_path, "scope1", ws)
    store.save("atlassian", clean_source("atlassian", AT), AT["token"])
    store.save("github", clean_source("github", GH), GH["token"])
    assert set(k for _, k in secrets.data) == {"sources-config", "atlassian-api-token", "github-token"}
    assert AT["token"] not in secrets.data[("scope1", "sources-config")]
    assert store.token("atlassian") == AT["token"] and store.config()["github"]["repos"][0]["name"] == "kb"
    store.save("atlassian", clean_source("atlassian", AT))  # no token: the stored one stays
    assert store.token("atlassian") == AT["token"]
    store.disconnect("atlassian")
    assert store.token("atlassian") is None and "atlassian" not in store.config() and store.token("github")
    store.disconnect("atlassian")  # deleting what is gone is fine
    assert not list(tmp_path.iterdir())  # nothing written locally in this mode


def test_databricks_mode_through_the_routes(tmp_path):
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    e = Env(tmp_path, store=SettingsStore(tmp_path / "unused", "scope1", ws))
    e.connect_all()
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["sources"]["atlassian"]["token_set"] and s["sources"]["github"]["connected"]
    assert all(AT["token"] not in v for v in secrets.data.values() if v != AT["token"])


class FakeJobs:
    def __init__(self, life="RUNNING", result=None):
        self.life, self.result, self.triggered = life, result, []

    def run_now(self, job_id):
        self.triggered.append(job_id)
        return SimpleNamespace(run_id=77)

    def get_run(self, run_id):
        assert run_id == 77
        return SimpleNamespace(state=SimpleNamespace(life_cycle_state=SimpleNamespace(value=self.life),
                                                     result_state=SimpleNamespace(value=self.result) if self.result else None))


def test_databricks_build_triggers_the_refresh_job(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb-service")
    jobs, secrets = FakeJobs(), FakeSecrets()
    ws = lambda: SimpleNamespace(jobs=jobs, secrets=secrets)  # noqa: E731
    e = Env(tmp_path, workspace=ws, store=SettingsStore(tmp_path / "x", "s", ws))
    e.connect_all()
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["build_available"] is False and s["build_unavailable_reason"] == "the refresh job is not deployed"
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 503
    monkeypatch.setenv("KB_REFRESH_JOB_ID", "123")
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 200
    assert jobs.triggered == [123]
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["build"]["state"] == "running" and "77" in s["build"]["message"]
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 409
    jobs.life, jobs.result = "TERMINATED", "SUCCESS"
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["build"]["state"] == "ok"
    jobs.life = "RUNNING"
    e.c.post("/settings/api/build", headers=ADMIN)
    jobs.life, jobs.result = "TERMINATED", "FAILED"
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["build"]["state"] == "failed"


def test_build_job_writes_toml_from_the_sources_scope(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("build_graph", Path(__file__).resolve().parents[1] / "deploy/databricks/jobs/build_graph.py")
    job = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    spec.loader.exec_module(job)
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    seed = SettingsStore(tmp_path / "seed", "sc", ws)
    seed.save("atlassian", clean_source("atlassian", AT), AT["token"])
    seed.save("github", clean_source("github", GH), GH["token"])
    seed.save("jira", clean_source("jira", {"jql": "project = ORB"}))
    for k in ("ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    path = job.config_from_scope("sc", work, ws)
    cfg = load_toml(path)
    assert cfg["repos"][0]["github"] == "Velan317/kb-intelgraph" and cfg["jira"]["url"] == AT["url"]
    import os
    assert os.environ["ATLASSIAN_API_TOKEN"] == AT["token"] and os.environ["GITHUB_TOKEN"] == GH["token"]
    assert AT["token"] not in path.read_text() and stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.delenv("ATLASSIAN_EMAIL"), monkeypatch.delenv("ATLASSIAN_API_TOKEN"), monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit):
        job.config_from_scope("empty", work, ws)
