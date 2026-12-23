"""Code, commits and tickets from the graph reach the answer's evidence and the console, under the map's visibility rule."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb import local_models, web_map
from kb.service import Config, create_app
from kb.settings_store import SettingsStore, clean_source

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
Q = "uploaded files knowledge conversation"
PAGE = {"id": "1", "title": "Orbit Overview", "url": "https://x/wiki/1", "body": "Orbit sends notifications to people who subscribe to topics."}


def build(tmp_path, with_source=True):
    from intelgraph.store import Store
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "know.py").write_text("def read_uploaded_files(conversation):\n    return conversation.files\n")
    s = Store(tmp_path / "graph.db")
    s.add_node("repo:ra", "repo", "ra", acl="code:ra", path=str(repo if with_source else tmp_path / "gone"))
    s.add_node("file:ra:know.py", "file", "know.py", text="know.py uploaded files", acl="code:ra", repo="ra", source_file="know.py")
    s.add_node("code:ra:read", "function", "read_uploaded_files", text="read_uploaded_files", acl="code:ra", repo="ra", source_file="know.py", line=1)
    s.add_node("git:ra:aaa", "commit", "Knowledge: read uploaded files by conversation", text="Knowledge: read uploaded files by conversation",
               acl="code:ra", repo="ra", author="Dev One", date="2026-11-02")
    s.add_node("jira:ORB-7", "story", "Hidden Spreadsheet Title", text="Hidden Spreadsheet Title uploaded files", acl="jira:ORB", key="ORB-7", status="Done")
    s.add_node("conf:1", "page", "Orbit Overview", text="Orbit Overview", acl="confluence:OPEN", page_id="1")
    s.add_edge("git:ra:aaa", "file:ra:know.py", "touches")
    s.add_edge("git:ra:aaa", "jira:ORB-7", "mentions")
    s.commit()
    s.close()


@pytest.fixture
def make(tmp_path, monkeypatch):
    async def by_ids(ids, tok):
        return [PAGE] if "1" in ids else []

    async def search(q, n, tok):
        return {"pages": [PAGE]}
    import kb.confluence_connector as cc
    monkeypatch.setattr(cc, "fetch_by_ids", by_ids)
    monkeypatch.setattr(cc, "fetch_pages", lambda q, max_pages, token_file: search(q, max_pages, token_file))
    monkeypatch.setattr(local_models, "cross_encode", lambda query, texts: [5.0 if "uploaded" in t else -5.0 for t in texts])
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    monkeypatch.delenv("KB_LLM", raising=False)

    def go(with_source=True):
        build(tmp_path, with_source)
        cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "intake-agent"})})
        c = TestClient(create_app(cfg))
        c.store, c.graph = SettingsStore(tmp_path / "settings"), tmp_path / "graph.db"
        return c
    return go


def ask(c, q=Q):
    r = c.post("/console/api/ask", json={"question": q}, headers=ME)
    assert r.status_code == 200, r.text
    return r.json()


def test_local_graph_code_and_commit_reach_the_evidence_and_related(make, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    with make() as c:
        d = ask(c)
    titles = [s["title"] for s in d["retrieval"]["sources"]]
    assert any(t.startswith("ra/know.py") for t in titles), titles  # located code read through the graph
    assert any(t.startswith("commit Knowledge: read uploaded files") for t in titles), titles
    texts = " ".join(s["text"] for s in d["retrieval"]["sources"])
    assert "conversation.files" in texts and "tickets: ORB-7" in texts and "files: know.py" in texts
    assert "ORB-7 Hidden Spreadsheet Title" in titles  # local: nothing is hidden
    r = d["related"]
    assert r["changes"][0]["label"].startswith("Knowledge") and r["changes"][0]["tickets"] == ["ORB-7"]
    assert r["code"][0]["file"] == "know.py" and r["issues"][0]["key"] == "ORB-7" and r["changes"][0]["why"]


def test_no_source_text_appends_no_code_passage(make, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    with make(with_source=False) as c:
        d = ask(c)
    titles = [s["title"] for s in d["retrieval"]["sources"]]
    assert not any(t.startswith("ra/know.py") for t in titles)
    assert any(t.startswith("commit ") for t in titles)  # the commit still shows


def test_closed_jira_hides_ticket_titles_in_passages_and_related(make, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    from test_map_visibility import person_sees_all
    with make() as c:
        person_sees_all(monkeypatch, c.graph)
        c.store.save("confluence", clean_source("confluence", {"spaces": ["OPEN"], "titles_open": True}))
        c.store.save("jira", clean_source("jira", {"jql": "project = X"}))  # saved, not opened
        r = c.post("/console/api/ask", json={"question": Q}, headers=ME)
    assert r.status_code == 200
    assert "Hidden Spreadsheet Title" not in r.text and "ORB-7" not in r.text
    d = r.json()
    assert d["related"]["issues"] == [] and d["related"]["changes"] and d["related"]["code"]
    assert any(s["title"].startswith("commit ") for s in d["retrieval"]["sources"])


def test_related_is_present_on_a_refusal(make, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.setattr(local_models, "cross_encode", lambda query, texts: [-9.0] * len(texts))
    with make() as c:
        d = ask(c)
    assert d["retrieval"]["status"] == "refused"
    assert d["related"]["changes"] and d["related"]["code"]
