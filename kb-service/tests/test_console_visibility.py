"""The console's graph_pages obey the map's visibility rule; the answer path is unaffected."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb import web_map
from kb.service import Config, create_app
from kb.settings_store import SettingsStore, clean_source
from test_map_visibility import build_graph, open_sources

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
Q = "quartz spec page overview"
LIVE = [{"id": "9", "title": "Live Evidence Page", "url": "https://x/wiki/9",
         "body": "The quartz spec page overview says the migration runs nightly and writes to the exceptions table."}]
CLOSED = ["Quartz Spec Page", "conf:2", "https://wiki.invalid/closed", "Open Overview Page", "conf:1", "text match"]


async def fetch(question, max_pages, token_file):
    return {"pages": LIVE}


@pytest.fixture
def client(tmp_path, monkeypatch):
    build_graph(tmp_path / "graph.db")
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "requirement-agent"})})
    with TestClient(create_app(cfg, fetch=fetch)) as c:
        c.store = SettingsStore(tmp_path / "settings")
        yield c


def ask(c):
    r = c.post("/console/api/ask", json={"question": Q}, headers=ME)
    assert r.status_code == 200
    return r.json(), r.text


def evidence_kept(body):
    assert [s["title"] for s in body["retrieval"]["sources"]] == ["Live Evidence Page"]  # live fetch, never filtered


def test_deployed_closed_source_shows_no_graph_page(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client)
    body, text = ask(client)
    assert body["graph_pages"] == []
    for s in CLOSED:
        assert s not in text, s
    evidence_kept(body)


def test_deployed_open_source_shows_titles(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client, confluence={"titles_open": True})
    body, _ = ask(client)
    titles = {p["title"] for p in body["graph_pages"]}
    assert "Quartz Spec Page" in titles and all(p["why"] for p in body["graph_pages"])
    evidence_kept(body)


def test_unreadable_settings_hide_graph_pages(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client, confluence={"titles_open": True})
    assert ask(client)[0]["graph_pages"]

    def boom(self):
        raise OSError("scope down")
    monkeypatch.setattr(SettingsStore, "config", boom)
    body, text = ask(client)
    assert body["graph_pages"] == [] and "Quartz Spec Page" not in text
    evidence_kept(body)


def test_local_mode_shows_everything(client, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    body, _ = ask(client)
    assert "Quartz Spec Page" in {p["title"] for p in body["graph_pages"]}
    evidence_kept(body)
