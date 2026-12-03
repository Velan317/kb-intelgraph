"""Databricks job tasks: which pages the pre-embed job picks up; where the tasks get their secrets."""
import importlib.util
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


def test_graph_build_reads_its_secrets_from_the_scope_and_never_prints_them(monkeypatch, capsys):
    job = _job("build_graph")
    asked = []

    def get(scope, key):
        asked.append((scope, key))
        return "s3cret-value"
    monkeypatch.setattr(job.assets, "_client", lambda: SimpleNamespace(dbutils=SimpleNamespace(secrets=SimpleNamespace(get=get))))
    monkeypatch.setattr(job.assets, "pull", lambda volume, name, local: False)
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
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda cmd: ran.append(cmd) or SimpleNamespace(returncode=1))
    monkeypatch.setattr(sys, "argv", ["build_graph.py", "--sources-scope", "kb-sources", "--volume", "/Volumes/c/s/v"])
    assert job.main() == 1 and str(tmp_path / "intelgraph.toml") in ran[0]
    # the bundle gives build_graph the sources scope and pre_embed the service scope; the app can start the job
    bundle = (ROOT / "deploy/databricks/databricks.yml").read_text()
    assert '"--sources-scope", "${var.sources_scope}"]' in bundle and '"--secret-scope", "${var.secret_scope}"]' in bundle
    assert "id: \"${resources.jobs.kb_refresh.id}\"" in bundle and "KB_ADMINS" in bundle and "KB_SOURCES_SCOPE" in bundle
    # every variable is in the bundle: its env list replaces app.yaml's, so a second list there would be dropped
    assert 'value_from: "kb-refresh-job"' in bundle and 'value_from: "kb-signing-key"' in bundle
    assert "env:" not in (ROOT / "deploy/databricks/kb-service/app.yaml").read_text()
