"""Browser screens: /map (read-only graph), the question console and its Confluence sign-in."""
import asyncio
import hashlib
import json
import stat
import sys
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from kb import generation, shared_read
from kb.confluence_connector import SIGN_IN, FileTokenStorage
from kb.service import Config, create_app
from mcp.shared.auth import OAuthToken

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
KEY = "test-signing-key"
PAGES = [{"id": "1", "title": "Ledger Reconciliation Service", "url": "https://x/wiki/1",
          "body": "The ledger reconciliation job runs nightly at 02:00 UTC and writes mismatches to the recon_exceptions table."}]
ME, OTHER = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}, {"X-Forwarded-Email": "other@x", "X-KB-Console": "1"}


async def plain_fetch(question, max_pages, token_file):
    return {"pages": PAGES}


def app_for(tmp_path, fetch=plain_fetch, graph=False):
    if graph:
        from intelgraph.store import Store
        s = Store(tmp_path / "graph.db")
        s.add_node("repo:r1", "repo", "r1")
        s.add_node("conf:1", "page", "Ledger Reconciliation Service", text="SECRET BODY TEXT")
        s.close()
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(tmp_path),
                  "KB_AGENT_PRINCIPALS": json.dumps({"sp-req@example": "intake-agent"})})
    return TestClient(create_app(cfg, fetch=fetch))


def token_path(tmp_path, who="me@x"):
    return tmp_path / "console-tokens" / f"{hashlib.sha256(who.encode()).hexdigest()[:32]}.json"


def test_map_serves_graph_and_hides_everything_that_writes(tmp_path):
    with app_for(tmp_path, graph=True) as c:
        g = c.get("/map/api/graph", headers=ME).json()
        assert {n["id"] for n in g["nodes"]} >= {"repo:r1", "conf:1"}
        assert "SECRET BODY TEXT" not in c.get("/map/api/node", params={"id": "conf:1"}, headers=ME).text
        for name in ("drafts", "review", "accuracy", "changes", "me", "feedback", "source"):
            assert c.get(f"/map/api/{name}", headers=ME).status_code == 404
        assert c.post("/map/api/feedback", headers=ME, json={}).status_code == 405
        page = c.get("/map", headers=ME).text
        assert "/map/static/app.js" in page and "/map/static/override.js" in page
        assert c.get("/map/api/graph").status_code == 401  # no Databricks identity


def test_console_needs_an_identity_and_the_console_header(tmp_path):
    with app_for(tmp_path) as c:
        assert c.get("/").status_code == 200  # the static page only
        assert c.post("/console/api/ask", json={"question": "ledger"}, headers={"X-Forwarded-Email": "me@x"}).status_code == 403
        assert c.post("/console/api/ask", json={"question": "ledger"}, headers={"X-KB-Console": "1"}).status_code == 401


def test_ask_returns_sources_draft_and_checked_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_LLM", "databricks:m")
    monkeypatch.setattr(generation, "generate_answer", lambda q, s: "The job runs nightly at 02:00 UTC [S1]. It runs at 05:00 UTC [S1].")
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    with app_for(tmp_path) as c:
        d = c.post("/console/api/ask", json={"question": "ledger reconciliation"}, headers=ME).json()
    assert d["retrieval"]["sources"][0]["title"] == "Ledger Reconciliation Service" and "relevance" in d["retrieval"]["sources"][0]
    assert d["draft"].startswith("The job runs") and d["final"]["status"] == "partial"
    assert "05:00" not in d["final"]["answer"] and d["final"]["removed"][0]["text"].startswith("It runs at 05:00")


def test_ask_without_a_model_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_LLM", raising=False)
    with app_for(tmp_path) as c:
        d = c.post("/console/api/ask", json={"question": "ledger reconciliation"}, headers=ME).json()
    assert "No answer model" in d["note"] and d["final"] is None and d["retrieval"]["sources"]


async def signin_fetch(question, max_pages, token_file):
    h = SIGN_IN.get()  # what the OAuth client does when there is no usable token
    await h["redirect_handler"]("https://auth.atlassian.com/authorize?state=st1&scope=write")
    await h["callback_handler"]()
    await FileTokenStorage(token_file).set_tokens(OAuthToken(access_token="secret-token", token_type="Bearer"))
    return {"pages": PAGES}


def owned_by(monkeypatch, email):
    """Atlassian's /me (who a token belongs to), faked: no network."""
    shared_read.OWNERS.clear()
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(200, json={"email": email})))


def test_sign_in_round_trip_and_sign_out(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_LLM", raising=False)
    owned_by(monkeypatch, "Me@X")
    with app_for(tmp_path, signin_fetch) as c:
        d = c.post("/console/api/ask", json={"question": "ledger"}, headers=ME).json()
        assert d["sign_in"].startswith("https://auth.atlassian.com/authorize") and "secret" not in json.dumps(d)
        assert "scope=read" in d["sign_in"] or "write" not in d["sign_in"].split("scope=")[1]  # narrowed to read
        assert c.get("/console/callback", params={"code": "c", "state": "nope"}, headers=ME).status_code == 400
        assert c.get("/console/callback", params={"code": "c", "state": "st1"}, headers=OTHER).status_code == 400
        r = c.get("/console/callback", params={"code": "c", "state": "st1"}, headers=ME)
        assert r.status_code == 200 and "Signed in, return to the console" in r.text
        f = token_path(tmp_path)
        assert f.exists() and stat.S_IMODE(f.stat().st_mode) == 0o600
        assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700
        assert c.get("/console/callback", params={"code": "c", "state": "st1"}, headers=ME).status_code == 400  # used once
        assert c.post("/console/api/sign-out", headers=ME).json() == {"ok": True}
        assert not f.exists()


def test_a_sign_in_with_someone_elses_atlassian_account_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_LLM", raising=False)
    owned_by(monkeypatch, "other@x")
    with app_for(tmp_path, signin_fetch) as c:
        assert "sign_in" in c.post("/console/api/ask", json={"question": "ledger"}, headers=ME).json()
        r = c.get("/console/callback", params={"code": "c", "state": "st1"}, headers=ME)
        assert r.status_code == 403 and "not yours" in r.text and "secret-token" not in r.text
        assert not token_path(tmp_path).exists()  # deleted: the next question asks for a sign-in again
    audit = "".join(p.read_text() for p in tmp_path.glob("audit-*.jsonl"))
    assert '"kb_console_sign_in"' in audit and "other@x" not in audit and "secret-token" not in audit


def test_expired_sign_in_is_refused(tmp_path, monkeypatch):
    import kb.web_console as wc
    monkeypatch.setattr(wc, "TTL", -1)
    with app_for(tmp_path, signin_fetch) as c:
        c.post("/console/api/ask", json={"question": "ledger"}, headers=ME)
        assert c.get("/console/callback", params={"code": "c", "state": "st1"}, headers=ME).status_code == 400


def test_signed_api_still_needs_a_signature(tmp_path):
    with app_for(tmp_path) as c:
        r = c.post("/api/read", json={"user": "u", "question": "ledger"}, headers={"X-Forwarded-Email": "sp-req@example"})
        assert r.status_code == 403


def test_map_one_graph_per_repository(tmp_path):
    with app_for(tmp_path, graph=True) as c:
        repos = c.get("/map/api/repos", headers=ME).json()
        assert repos == [{"name": "r1", "nodes": 0, "pinned": False}]
        g = c.get("/map/api/graph", params={"repo": "r1"}, headers=ME).json()
        assert [n["id"] for n in g["nodes"]] == ["repo:r1"] and g["repo"] == "r1"
        assert "no repository" in c.get("/map/api/graph", params={"repo": "zz"}, headers=ME).json()["detail"]
        assert c.get("/map/api/search", params={"q": "ledger", "repo": "r1"}, headers=ME).json() == {"results": [], "other": 1}
        assert "SECRET BODY TEXT" not in c.get("/map/api/node", params={"id": "conf:1", "repo": "r1"}, headers=ME).text
        assert c.get("/map/api/repos").status_code == 401 and c.get("/map/api/graph?repo=r1").status_code == 401
