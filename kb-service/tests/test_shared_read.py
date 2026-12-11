"""KB_SHARED_READ: the opt-in dev fallback to the stored Atlassian key. Fake HTTP only; no network."""
import asyncio
import json
import logging
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kb import service, shared_read
from kb.confluence_connector import SignInRequired
from kb.service import Config, create_app, sign
from kb.settings_store import SettingsStore

SITE, EMAIL, TOKEN = "https://example.atlassian.net", "reader@example.com", "tok-SECRET-123"
KEY = "test-signing-key"
WHO = {"X-Forwarded-Email": "person@example.com"}
PAGES = {  # page id -> (space key, title, storage body)
    "11": ("ORBIT", "Orbit Notify Retries", "<p>Orbit Notify retries a failed push <b>three</b> times.</p><ac:structured-macro><ac:plain-text-body><![CDATA[retry_max=3]]></ac:plain-text-body></ac:structured-macro>"),
    "12": ("HR", "Salary Bands", "<p>Secret salary text.</p>"),
}
calls: list[httpx.Request] = []


def rest(request: httpx.Request) -> httpx.Response:
    calls.append(request)
    path = request.url.path
    if path == "/wiki/rest/api/search":
        cql = request.url.params["cql"]
        hit = lambda pid: {"content": {"id": pid, "title": PAGES[pid][1], "_links": {"webui": f"/spaces/{PAGES[pid][0]}/pages/{pid}"}},  # noqa: E731
                           "resultGlobalContainer": {"title": PAGES[pid][0]}, "lastModified": "2026-01-02T00:00:00Z"}
        ids = [p for p, v in PAGES.items() if f'"{v[0]}"' in cql]  # the fake honours the space restriction
        return httpx.Response(200, json={"totalSize": len(ids), "results": [hit(p) for p in ids]})
    pid = path.rsplit("/", 1)[1]
    if pid not in PAGES:
        return httpx.Response(404, json={})
    space, title, body = PAGES[pid]
    return httpx.Response(200, json={"id": pid, "title": title, "status": "current", "space": {"key": space, "name": space},
                                     "version": {"number": 4, "when": "2026-01-02T00:00:00Z"}, "_links": {"webui": f"/spaces/{space}/pages/{pid}"},
                                     "body": {"storage": {"value": body}}})


@pytest.fixture(autouse=True)
def fake_http(monkeypatch):
    calls.clear()
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(rest))
    monkeypatch.delenv("KB_SHARED_READ", raising=False)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "intelgraph" / "src"))  # the graph lookup service._fetch builds


def settings(tmp_path, creds=True, spaces=("ORBIT",)):
    s = SettingsStore(tmp_path / "settings")
    if creds:
        s.save("atlassian", {"url": SITE, "email": EMAIL}, token=TOKEN)
    if spaces:
        s.save("confluence", {"spaces": list(spaces), "titles_open": False, "titles_only": False})
    return s


def mcp_marker(monkeypatch, raises=True):
    """The personal-sign-in path (the MCP client), replaced by a marker."""
    seen = []

    async def fetch_pages(q, max_pages=10, token_file=None):
        seen.append(q)
        if raises:
            raise SignInRequired("x")
        return {"pages": [{"id": "99", "title": "Personal", "body": "b"}]}
    monkeypatch.setattr("kb.confluence_connector.fetch_pages", fetch_pages)
    return seen


def run_fetch(tmp_path, store, tok_name="u.json", question="orbit notify retries"):
    tok = tmp_path / tok_name
    return asyncio.run(service._fetch(tmp_path / "graph.db", store=store)(question, 5, tok)), tok


def test_off_by_default(tmp_path, monkeypatch):
    seen = mcp_marker(monkeypatch, raises=False)
    out, _ = run_fetch(tmp_path, settings(tmp_path))
    assert out["pages"][0]["id"] == "99" and "shared_read" not in out and seen and not calls


def test_on_without_sign_in_reads_over_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_SHARED_READ", "1")
    seen = mcp_marker(monkeypatch)
    out, _ = run_fetch(tmp_path, settings(tmp_path))
    assert not seen and out["shared_read"] is True
    page = out["pages"][0]
    assert {"id", "title", "space", "url", "updated", "match", "body"} <= set(page) and page["id"] == "11"
    assert page["url"] == SITE + "/wiki/spaces/ORBIT/pages/11" and page["match"] == "strict"
    assert "Orbit Notify retries a failed push three times." in page["body"] and "retry_max=3" in page["body"] and "<" not in page["body"]
    assert [p["id"] for p in out["pages"]] == ["11"]  # the HR space is not in the configured list
    assert all(c.method == "GET" and c.url.host == "example.atlassian.net" for c in calls)
    assert all(c.headers["authorization"].startswith("Basic ") for c in calls)
    assert 'space in ("ORBIT")' in calls[0].url.params["cql"]


def test_personal_sign_in_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_SHARED_READ", "1")
    seen = mcp_marker(monkeypatch, raises=False)
    tok = tmp_path / "u.json"
    tok.write_text(json.dumps({"tokens": {"access_token": "t"}}))
    out, _ = run_fetch(tmp_path, settings(tmp_path))
    assert seen and out["pages"][0]["id"] == "99" and "shared_read" not in out and not calls


@pytest.mark.parametrize("creds,spaces", [(False, ("ORBIT",)), (True, ())])
def test_no_credentials_or_no_spaces_means_sign_in(tmp_path, monkeypatch, creds, spaces):
    monkeypatch.setenv("KB_SHARED_READ", "1")
    seen = mcp_marker(monkeypatch)
    with pytest.raises(SignInRequired):
        run_fetch(tmp_path, settings(tmp_path, creds, spaces))
    assert seen and not calls


def test_by_ids_drops_pages_outside_the_spaces_and_carries_trust_facts(tmp_path):
    r = shared_read.Reader(SITE, EMAIL, TOKEN, ["ORBIT"])
    pages = asyncio.run(r.by_ids(["11", "12", "404", "../x"], tmp_path / "t"))
    assert [p["id"] for p in pages] == ["11"]
    assert pages[0]["match"] == "graph" and pages[0]["status"] == "current" and pages[0]["version"] == 4 and pages[0]["modified"]


def test_rest_failure_ends_as_sign_in_required_and_leaks_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("KB_SHARED_READ", "1")
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    seen = mcp_marker(monkeypatch)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SignInRequired):
        run_fetch(tmp_path, settings(tmp_path))
    assert seen
    assert not any(s in caplog.text for s in (TOKEN, EMAIL, "example.atlassian.net"))


def test_network_error_is_not_a_500(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("KB_SHARED_READ", "1")

    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")  # httpx messages can carry the address
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(boom))
    mcp_marker(monkeypatch)
    with pytest.raises(SignInRequired):
        run_fetch(tmp_path, settings(tmp_path))
    assert "example.atlassian.net" not in caplog.text


def api(tmp_path, monkeypatch, on=True, creds=True):
    if on:
        monkeypatch.setenv("KB_SHARED_READ", "1")
    settings(tmp_path, creds)
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_AGENT_PRINCIPALS": json.dumps({"sp-fta@example": "functional-test-case"}), "KB_DATA_DIR": str(tmp_path)})
    return TestClient(create_app(cfg))


def read(c, question="orbit notify retries"):
    body, ts = json.dumps({"user": "u1", "question": question}).encode(), str(int(time.time()))
    return c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp-fta@example", "X-KB-Timestamp": ts,
                                                      "X-KB-Signature": sign(KEY.encode(), ts, body)})


def test_api_read_is_audited_and_never_exposes_the_key(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    c = api(tmp_path, monkeypatch)
    assert c.get("/api/health").json()["shared_read"] is True
    r = read(c)
    assert r.status_code == 200 and r.json()["context"]["sources"][0]["title"] == "Orbit Notify Retries"
    audit = "".join(p.read_text() for p in tmp_path.glob("audit-*.jsonl"))
    assert '"shared_read":true' in audit
    assert not any(x in r.text for x in (TOKEN, EMAIL))  # the response carries page URLs (citations), which hold the site
    for text in (audit, caplog.text, json.dumps(c.get("/api/health").json()), c.get("/console/api/state", headers=WHO).text):
        assert [s for s in (TOKEN, EMAIL, "example.atlassian.net") if s in text] == []
    assert c.get("/console/api/state", headers=WHO).json()["shared_read"] is True


def test_api_off_by_default_and_no_marker(tmp_path, monkeypatch):
    mcp_marker(monkeypatch)
    c = api(tmp_path, monkeypatch, on=False)
    assert c.get("/api/health").json()["shared_read"] is False and c.get("/console/api/state", headers=WHO).json()["shared_read"] is False
    r = read(c)
    assert r.status_code == 401 and r.json() == {"error": "sign_in_required"} and not calls


def test_api_rest_failure_is_401_not_500(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(500)))
    mcp_marker(monkeypatch)
    r = read(api(tmp_path, monkeypatch))
    assert r.status_code == 401 and r.json() == {"error": "sign_in_required"}
