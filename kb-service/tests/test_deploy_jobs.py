"""Databricks job tasks: which pages the pre-embed job picks up; where the tasks get their secrets."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def _job(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "deploy/databricks/jobs" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pre_embed_picks_pages_changed_since_last_run_and_skips_stubs(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
    from intelgraph.store import Store
    s = Store(tmp_path / "g.db")
    s.add_node("conf:1", "page", "Old", page_id="1", last_changed_at="2026-11-01T00:00:00+00:00")
    s.add_node("conf:2", "page", "New", page_id="2", last_changed_at="2026-11-25T10:00:00+00:00")
    s.add_node("conf:3", "page", "3", stub=True)  # only referenced, never loaded: nothing to fetch
    s.add_node("conf:4", "page", "Unknown age", page_id="4")  # no timestamp: re-embed to be safe
    s.close()
    job = _job("precompute")
    assert sorted(job.changed_pages(tmp_path / "g.db", "2026-11-20T00:00:00+00:00")) == ["2", "4"]
    assert sorted(job.changed_pages(tmp_path / "g.db", None)) == ["1", "2", "4"]


def test_pre_embed_retries_pages_it_could_not_fetch_and_forgets_pages_gone_from_the_graph(monkeypatch, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
    from intelgraph.store import Store
    from kb import confluence_connector, local_models, precompute
    s = Store(tmp_path / "g.db")
    for i in "12":
        s.add_node(f"conf:{i}", "page", i, page_id=i)
    s.close()
    monkeypatch.setenv("KB_PREEMBED_TOKEN", '{"access_token": "t"}')
    for k, v in {"KB_VECTOR_DB": str(tmp_path / "vectors.db"), "KB_EMBEDDING_BACKEND": "hash", "KB_NONINTERACTIVE": "1", "KB_MODEL_CACHE": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)  # main() sets these itself: set here first so monkeypatch restores them
    local_models._vector_db.cache_clear()
    db = local_models._vector_db()
    db.executemany("INSERT INTO vec VALUES (?, 'm', x'00')", [(b"a",), (b"b",)])
    db.executemany("INSERT INTO passage VALUES (?, ?)", [(b"a", "1"), (b"b", "9")])  # page 9 is not in the graph
    db.commit()
    job = _job("precompute")
    state = {}
    shutil.copy(tmp_path / "g.db", tmp_path / "published.db")

    def pull(volume, name, local):
        if name == "graph.db":
            shutil.copy(tmp_path / "published.db", local)
        elif name == "precompute_state.json" and state:
            Path(local).write_text(json.dumps(state))
        return name == "graph.db" or (name == "precompute_state.json" and bool(state))
    monkeypatch.setattr(job.assets, "pull", pull)
    monkeypatch.setattr(job.assets, "pull_dir", lambda *a: None)
    monkeypatch.setattr(job.assets, "push", lambda f, v, n: state.update(json.loads(Path(f).read_text())) if n.endswith(".json") else None)
    monkeypatch.setattr(job.ops_checks, "snapshot", lambda *a: None)
    monkeypatch.setattr(job.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "work"))
    (tmp_path / "work").mkdir()
    asked = []

    async def fetch(ids, token):
        asked.append(list(ids))
        return [{"id": "1", "title": "t", "body": "b"}]  # page 2 cannot be opened
    monkeypatch.setattr(confluence_connector, "fetch_by_ids", fetch)
    monkeypatch.setattr(precompute, "warm", lambda pages: 1)
    monkeypatch.setattr(sys, "argv", ["precompute.py", "--volume", "/Volumes/c/s/v"])
    assert job.main() == 0 and state["retry"] == ["2"]
    assert db.execute("SELECT key FROM passage").fetchall() == [(b"a",)] and db.execute("SELECT key FROM vec").fetchall() == [(b"a",)]
    assert job.main() == 0 and "2" in asked[-1]  # asked for again although nothing changed since
    local_models._vector_db.cache_clear()


def test_graph_build_reads_its_secrets_from_the_scope_and_never_prints_them(monkeypatch, capsys):
    job = _job("build_graph")
    asked = []

    def get(scope, key):
        asked.append((scope, key))
        return "s3cret-value"
    monkeypatch.setattr(job.assets, "_client", lambda: SimpleNamespace(dbutils=SimpleNamespace(secrets=SimpleNamespace(get=get))))
    monkeypatch.setattr(job.assets, "pull", lambda volume, name, local: False)
    monkeypatch.setattr(job.assets, "pull_dir", lambda *a: 0)  # no model files on the volume
    monkeypatch.setenv("ATLASSIAN_EMAIL", "svc@example.com")  # already provided: kept, not fetched
    monkeypatch.setenv("ATLASSIAN_API_TOKEN", "")
    seen = {}

    def run(cmd):  # the intelgraph build: must see both in its environment
        import os
        seen.update(email=os.environ["ATLASSIAN_EMAIL"], token=os.environ["ATLASSIAN_API_TOKEN"])
        return SimpleNamespace(returncode=1)  # stop before the upload
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["build_graph.py", "--config", "c.toml", "--volume", "/Volumes/c/s/v", "--secret-scope", "kb-service"])
    assert job.main() == 1
    assert seen == {"email": "svc@example.com", "token": "s3cret-value"} and asked == [("kb-service", "ATLASSIAN_API_TOKEN")]
    out = capsys.readouterr()
    assert "s3cret-value" not in out.out + out.err


def test_graph_build_with_sources_scope_needs_no_config_and_bundle_wires_it(monkeypatch, tmp_path):
    job = _job("build_graph")
    monkeypatch.setattr(job, "config_from_scope", lambda scope, work: tmp_path / "intelgraph.toml")
    monkeypatch.setattr(job.assets, "pull", lambda volume, name, local: False)
    pulled = []
    monkeypatch.setattr(job.assets, "pull_dir", lambda volume, name, local: pulled.append((name, local)) or 3)  # the app's model files
    monkeypatch.delenv("KB_MODEL_CACHE", raising=False)
    ran = []
    import os
    monkeypatch.setattr(subprocess, "run", lambda cmd: ran.append((cmd, os.environ.get("KB_MODEL_CACHE"))) or SimpleNamespace(returncode=1))
    monkeypatch.setattr(sys, "argv", ["build_graph.py", "--sources-scope", "kb-sources", "--volume", "/Volumes/c/s/v"])
    assert job.main() == 1 and str(tmp_path / "intelgraph.toml") in ran[0][0]
    assert pulled[0][0] == "models" and ran[0][1] == str(pulled[0][1])  # the build embeds with the same model files the app loads
    # the bundle gives build_graph the sources scope; no pre-embed task (it stored page-body vectors); the app can start the job
    bundle = (ROOT / "deploy/databricks/databricks.yml").read_text()
    assert '"--sources-scope", "${var.sources_scope}"]' in bundle and "precompute.py" not in bundle
    assert "id: \"${resources.jobs.kb_refresh.id}\"" in bundle and "KB_ADMINS" in bundle and "KB_SOURCES_SCOPE" in bundle
    # every variable is in the bundle: its env list replaces app.yaml's, so a second list there would be dropped
    assert 'value_from: "kb-refresh-job"' in bundle and 'value_from: "kb-signing-key"' in bundle
    assert "env:" not in (ROOT / "deploy/databricks/kb-service/app.yaml").read_text()


def test_no_page_body_vectors_are_kept_on_databricks(monkeypatch, tmp_path):
    from kb import local_models
    monkeypatch.setenv("KB_VECTOR_DB", str(tmp_path / "vectors.db"))
    for var in ("DATABRICKS_APP_NAME", "DATABRICKS_RUNTIME_VERSION"):  # a deployed app; job compute
        monkeypatch.setenv(var, "x")
        local_models._vector_db.cache_clear()
        assert local_models._vector_db() is None and not (tmp_path / "vectors.db").exists()
        monkeypatch.setattr(sys, "argv", ["precompute.py", "--volume", "/Volumes/c/s/v"])
        assert _job("precompute").main() == 1  # the pre-embed job refuses
        monkeypatch.delenv(var)
    local_models._vector_db.cache_clear()
