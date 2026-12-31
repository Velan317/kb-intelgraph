"""KB service (Databricks Apps): who may call, signed requests, read -> guard round trip, tampering."""
import asyncio
import hashlib
import json
import logging
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kb import generation, service, shared_read
from kb.confluence_connector import SignInRequired
from kb.service import Config, create_app, sign

KEY = "test-signing-key"
PAGES = [{"id": "1", "title": "Ledger Reconciliation Service", "url": "https://x/wiki/1",
          "body": "The ledger reconciliation job runs nightly at 02:00 UTC and writes mismatches to the recon_exceptions table."}]


async def fetch(question, max_pages, token_file):
    return {"pages": PAGES}


def config(tmp_path, **env):
    return Config({"KB_SIGNING_KEY": KEY, "KB_AGENT_PRINCIPALS": json.dumps({"sp-fta@example": "test-agent", "sp-req@example": "intake-agent"}),
                   "KB_DATA_DIR": str(tmp_path), **env})


def client(tmp_path, fetch=fetch):
    return TestClient(create_app(config(tmp_path), fetch=fetch))


def call(c, path, payload, who="sp-fta@example", key=KEY, ts=None):
    body = json.dumps(payload).encode()
    ts = ts or str(int(time.time()))
    return c.post(path, content=body, headers={"X-Forwarded-Email": who, "X-KB-Timestamp": ts,
                                                "X-KB-Signature": sign(key.encode(), ts, body)})


@pytest.fixture(autouse=True)
def atlassian_me(monkeypatch):
    """No call leaves the test: every access token belongs to the user "u1"."""
    shared_read.OWNERS.clear()
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(200, json={"email": "U1", "account_id": "acc-1"})))


def test_token_must_belong_to_the_claimed_user(tmp_path, monkeypatch, caplog):
    c = client(tmp_path)
    tok = {"access_token": "secret-tok", "token_type": "Bearer"}
    r = call(c, "/api/read", {"user": "someone-else", "question": "ledger reconciliation", "atlassian_token": tok})
    assert r.status_code == 403 and "secret-tok" not in r.text and "secret-tok" not in caplog.text and not (tmp_path / "tokens").exists()
    assert call(c, "/api/read", {"user": "acc-1", "question": "ledger reconciliation", "atlassian_token": tok}).status_code == 200  # account id also matches
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    shared_read.OWNERS.clear()  # owner cannot be told: refused
    assert call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation", "atlassian_token": tok}).status_code == 403


def test_a_replay_is_refused_after_a_restart(tmp_path):
    q, ts = {"user": "u1", "question": "ledger reconciliation"}, str(int(time.time()))
    assert call(client(tmp_path), "/api/read", q, ts=ts).status_code == 200
    assert call(client(tmp_path), "/api/read", q, ts=ts).status_code == 403  # a new app on the same data dir


def test_health_counts_failed_graph_sources_and_says_whether_the_audit_chain_is_signed(tmp_path, monkeypatch):
    from intelgraph.store import Store
    assert client(tmp_path).get("/api/health").json()["audit_signed"] is False
    g = Store(tmp_path / "graph.db")
    g.set_meta("source_errors", json.dumps({"jira": "timeout", "confluence": "401"}))
    g.close()
    monkeypatch.setenv("KB_AUDIT_NOTARY_KEY", "11" * 32)
    h = client(tmp_path).get("/api/health").json()
    assert h["graph_sources_failed"] == 2 and h["audit_signed"] is True  # unauthenticated: a count, never the names
    assert "confluence" not in json.dumps(h) and "jira" not in json.dumps(h)
    monkeypatch.setenv("KB_AUDIT_NOTARY_KEY", "not a key")
    with pytest.raises(RuntimeError, match="Ed25519"):
        client(tmp_path)


def test_signed_known_agent_reads_then_guards(tmp_path, monkeypatch):
    c = client(tmp_path)
    r = call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation", "atlassian_token": {"access_token": "t", "token_type": "Bearer"}})
    assert r.status_code == 200 and r.json()["context"]["status"] == "ok"
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    g = call(c, "/api/guard", {**r.json(), "answer": "The job runs nightly at 02:00 UTC [S1]. It runs at 05:00 UTC [S1]."})
    assert g.status_code == 200 and g.json()["status"] == "partial" and "05:00" not in g.json()["answer"]


def test_guard_answers_503_json_when_the_model_is_down(tmp_path, monkeypatch):
    c = client(tmp_path)
    r = call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation"})

    def down(system, user, max_tokens=400):
        raise ConnectionError("no model")
    monkeypatch.setattr(generation, "chat", down)
    g = call(c, "/api/guard", {**r.json(), "answer": "The job runs nightly at 02:00 UTC [S1]."})
    assert g.status_code == 503 and "not checked" in g.json()["detail"]


def test_unknown_caller_bad_signature_and_replay_are_refused(tmp_path):
    c = client(tmp_path)
    q = {"user": "u1", "question": "ledger"}
    assert call(c, "/api/read", q, who="sp-stranger@example").status_code == 403
    assert call(c, "/api/read", q, key="wrong-key").status_code == 403
    assert call(c, "/api/read", q, ts=str(int(time.time()) - 3600)).status_code == 403  # stale: replay window
    assert c.get("/api/health").json()["status"] == "ok"


def test_guard_rejects_a_context_the_service_did_not_issue(tmp_path):
    c = client(tmp_path)
    r = call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation"}).json()
    r["context"]["sources"][0]["text"] = "The job runs at 05:00 UTC."  # an edited source would make a false answer pass
    assert call(c, "/api/guard", {**r, "answer": "It runs at 05:00 UTC [S1]."}).status_code == 400


def test_config_refuses_to_start_without_a_signing_key_or_principals():
    for env in ({"KB_AGENT_PRINCIPALS": "{\"a\": \"b\"}"}, {"KB_SIGNING_KEY": "k"}):
        try:
            Config(env)
        except RuntimeError:
            continue
        raise AssertionError(f"started without required settings: {env}")


def test_agent_identity_is_reissued_when_it_expires(tmp_path, monkeypatch):
    import kb.zerotrust.svid as svid
    real = svid.issue_leaf_svid
    monkeypatch.setattr(svid, "issue_leaf_svid", lambda sid, ca, key, ttl_seconds=3600: real(sid, ca, key, ttl_seconds=2))
    c = client(tmp_path)  # the app picks up the 2-second lifetime
    assert call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation"}).status_code == 200
    time.sleep(3)  # the first identity has now expired for real
    r = call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation"})
    assert r.status_code == 200, r.text  # before the fix: 403 "SVID is expired" on every request after the first lifetime


def test_graph_published_after_startup_is_used_without_a_restart(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
    import intelgraph.locate
    from intelgraph.store import Store
    from kb import confluence_connector

    async def fetch_pages(q, max_pages, token_file):
        return {"pages": PAGES}

    async def fetch_by_ids(ids, token_file):
        return []
    monkeypatch.setattr(confluence_connector, "fetch_pages", fetch_pages)
    monkeypatch.setattr(confluence_connector, "fetch_by_ids", fetch_by_ids)
    monkeypatch.setattr(intelgraph.locate, "locate", lambda store, q: {"pages": [], "code": []})
    route = service._fetch(tmp_path / "graph.db")  # built at startup, before any graph exists
    assert "located" not in asyncio.run(route("ledger", 5, tmp_path / "t.json"))  # search alone
    Store(tmp_path / "graph.db").close()  # the refresher pulls the first published graph
    assert "located" in asyncio.run(route("ledger", 5, tmp_path / "t.json"))  # before the fix: still search alone


def test_user_token_is_on_disk_only_while_its_request_runs(tmp_path):
    during = []

    async def fetch_checks_token(question, max_pages, token_file):
        during.append(token_file.exists() and token_file.stat().st_mode & 0o077 == 0)  # there, and private
        if "fail" in question:
            raise RuntimeError("confluence unavailable")
        return {"pages": PAGES}
    c = client(tmp_path, fetch=fetch_checks_token)
    token = {"access_token": "t", "token_type": "Bearer"}
    assert call(c, "/api/read", {"user": "u1", "question": "ledger reconciliation", "atlassian_token": token}).status_code == 200
    r = call(c, "/api/read", {"user": "u1", "question": "fail", "atlassian_token": token})
    assert r.status_code == 502 and "confluence unavailable" not in r.text  # a clear 502, never the error's message
    assert during == [True, True] and list((tmp_path / "tokens").iterdir()) == []  # removed on success and on failure
    # A token file this request did not write (a local sign-in) is left alone.
    own = tmp_path / "tokens" / f"{hashlib.sha256(b'u2').hexdigest()[:32]}.json"
    own.write_text("{}")
    assert call(c, "/api/read", {"user": "u2", "question": "ledger reconciliation"}).status_code == 200 and own.exists()


def test_sign_in_required_is_matched_by_type_and_logged_as_one_line(tmp_path, caplog):
    async def signed_out(question, max_pages, token_file):
        if "outage" in question:
            raise RuntimeError("upstream said: sign-in required")  # not a SignInRequired: must not become a 401
        raise ExceptionGroup("task group", [ExceptionGroup("inner", [SignInRequired("expired")])])
    c = client(tmp_path, fetch=signed_out)
    with caplog.at_level(logging.INFO, logger="kb.service"):
        r = call(c, "/api/read", {"user": "u1", "question": "ledger"})
    assert r.status_code == 401 and r.json() == {"error": "sign_in_required"}
    ours = [rec for rec in caplog.records if rec.name == "kb.service"]
    assert len(ours) == 1 and ours[0].exc_info is None  # one line, no traceback
    assert call(c, "/api/read", {"user": "u1", "question": "outage"}).status_code == 502  # not a 401


def test_a_signed_request_is_accepted_once(tmp_path):
    c = client(tmp_path)
    ts = str(int(time.time()))
    q = {"user": "u1", "question": "ledger reconciliation"}
    assert call(c, "/api/read", q, ts=ts).status_code == 200
    assert call(c, "/api/read", q, ts=ts).status_code == 403  # the same timestamp + signature again: a replay
    assert call(c, "/api/read", {**q, "question": "ledger"}, ts=ts).status_code == 200  # another request, same second


def test_audit_chain_goes_to_its_own_volume_when_one_is_set(tmp_path, monkeypatch):
    from kb import assets
    pushed = []
    monkeypatch.setattr(assets, "push", lambda local, volume, name: pushed.append((volume, name)))
    chain = tmp_path / "audit-20261130.jsonl"
    chain.write_text("{}")
    service._refresh_once(config(tmp_path, KB_ASSET_VOLUME="/Volumes/c/s/kb_assets", KB_AUDIT_VOLUME="/Volumes/c/s/kb_audit"), chain, {})
    service._refresh_once(config(tmp_path, KB_ASSET_VOLUME="/Volumes/c/s/kb_assets"), chain, {})  # unset: as before
    assert pushed == [("/Volumes/c/s/kb_audit", "audit/kb-service-audit-20261130.jsonl"),
                      ("/Volumes/c/s/kb_assets", "audit/kb-service-audit-20261130.jsonl")]


def test_a_retry_in_the_same_second_is_accepted_with_a_nonce(tmp_path):
    c = client(tmp_path)
    ts, body = str(int(time.time())), json.dumps({"user": "u1", "question": "ledger reconciliation"}).encode()

    def post(nonce, signed_nonce=None):
        return c.post("/api/read", content=body, headers={
            "X-Forwarded-Email": "sp-fta@example", "X-KB-Timestamp": ts, "X-KB-Nonce": nonce,
            "X-KB-Signature": sign(KEY.encode(), ts, body, nonce if signed_nonce is None else signed_nonce)})
    assert post("attempt-0001").status_code == 200
    assert post("attempt-0002").status_code == 200  # same body, same second, new nonce: before the fix a 403
    assert post("attempt-0002").status_code == 403  # the same nonce again is still a replay
    assert post("attempt-0003", signed_nonce="attempt-0002").status_code == 403  # the nonce is signed, not decoration
    assert post("bad nonce!").status_code == 403


MENU = [{"id": "3", "title": "Cafeteria menu", "url": "https://x/wiki/3", "body": "Tuesday is pasta day. Friday is fish and chips."}]
QUESTION = "When does the ledger reconciliation job run?"
REQ = "sp-req@example"  # intake-agent: its profile refuses at the evidence gate, the one refusal that is retried


class Wiki:
    """Stub Confluence: the ledger page is found only by a query containing `key`. The re-ranker is
    stubbed too (no model is loaded): the ledger passage is relevant, anything else is not."""
    def __init__(self, key, monkeypatch):
        from kb import local_models
        monkeypatch.setattr(local_models, "cross_encode", lambda query, texts: [5.0 if "reconciliation" in t else -5.0 for t in texts])
        self.key, self.queries = key, []

    async def __call__(self, query, max_pages, token_file):
        self.queries.append(query)
        return {"pages": PAGES if self.key in query else MENU}


def test_agentic_read_retries_with_a_rewrite_and_signs_the_context_it_returns(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_LLM", "databricks:stub-endpoint")
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "nightly recon schedule")
    wiki = Wiki("nightly recon", monkeypatch)
    c = client(tmp_path, fetch=wiki)
    plain = call(c, "/api/read", {"user": "u1", "question": QUESTION}, who=REQ).json()
    assert plain["context"]["status"] == "refused" and set(plain) == {"context", "context_sig", "request_id", "trace"}  # default: one pass, as before
    r = call(c, "/api/read", {"user": "u1", "question": QUESTION, "agentic": True}, who=REQ).json()
    assert r["agentic"] is True and r["context"]["status"] == "ok" and wiki.queries[-1] == "nightly recon schedule"
    assert [(p["query"], p["status"]) for p in r["passes"]] == [(QUESTION, "refused"), ("nightly recon schedule", "ok")]
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    g = call(c, "/api/guard", {"context": r["context"], "context_sig": r["context_sig"], "answer": "The job runs nightly at 02:00 UTC [S1]."}, who=REQ)
    assert g.status_code == 200 and g.json()["status"] == "answered"  # the signature covers the retry's context


def test_agentic_read_without_a_model_is_one_pass_and_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_LLM", raising=False)
    monkeypatch.setattr(generation, "chat", lambda *a, **k: pytest.fail("no model configured: nothing may call one"))
    wiki = Wiki("nightly recon", monkeypatch)
    c = client(tmp_path, fetch=wiki)
    r = call(c, "/api/read", {"user": "u1", "question": QUESTION, "agentic": True}, who=REQ)
    assert r.status_code == 200 and r.json()["agentic"] == "unavailable: no model configured"
    assert r.json()["context"]["status"] == "refused" and wiki.queries == [QUESTION]
    assert [(p["query"], p["status"]) for p in r.json()["passes"]] == [(QUESTION, "refused")]
    g = call(c, "/api/guard", {"context": r.json()["context"], "context_sig": r.json()["context_sig"], "answer": "It runs at 02:00 [S1]."}, who=REQ)
    assert g.status_code == 200  # the context is signed as returned


def test_agentic_read_survives_a_failing_model(tmp_path, monkeypatch):
    def down(system, user, max_tokens=400):
        raise ConnectionError("serving endpoint unreachable")
    monkeypatch.setenv("KB_LLM", "databricks:stub-endpoint")
    monkeypatch.setattr(generation, "chat", down)
    r = call(client(tmp_path, fetch=Wiki("nightly recon", monkeypatch)), "/api/read", {"user": "u1", "question": QUESTION, "agentic": True}, who=REQ)
    assert r.status_code == 200 and r.json()["agentic"] == "unavailable: model call failed"
    assert r.json()["context"]["status"] == "refused" and len(r.json()["passes"]) == 1


def test_a_read_without_a_token_leaves_nothing_at_the_users_token_path(tmp_path, monkeypatch):
    """The real MCP OAuth client against a stub authorization server: it saves a client registration at
    the token path before it finds nobody can sign in (observation 25)."""
    import httpx2
    from kb import confluence_connector as cc
    monkeypatch.setenv("KB_NONINTERACTIVE", "1")
    written = []

    def server(request):
        p = request.url.path
        if "oauth-authorization-server" in p:
            return httpx2.Response(200, json={
                "issuer": "https://mcp.atlassian.com", "authorization_endpoint": "https://mcp.atlassian.com/authorize",
                "token_endpoint": "https://mcp.atlassian.com/token", "registration_endpoint": "https://mcp.atlassian.com/register",
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"]})
        if p == "/register":
            return httpx2.Response(201, json={**json.loads(request.content), "client_id": "dyn-123"})
        return httpx2.Response(404 if "oauth-protected-resource" in p else 401)

    async def live_fetch(question, max_pages, token_file):
        try:
            async with httpx2.AsyncClient(auth=cc._auth(token_file), transport=httpx2.MockTransport(server)) as http:
                await http.post(cc.MCP_URL, json={})
        finally:
            written.append(token_file.exists() and "client" in json.loads(token_file.read_text()))
        return {"pages": PAGES}
    c = client(tmp_path, fetch=live_fetch)
    assert call(c, "/api/read", {"user": "u1", "question": "ledger"}).status_code == 401
    assert written == [True]  # the client did write its registration there
    assert list((tmp_path / "tokens").iterdir()) == []  # before the fix: one file per user, never removed


def test_malformed_signed_bodies_are_400_not_500(tmp_path):
    c = TestClient(create_app(config(tmp_path), fetch=fetch), raise_server_exceptions=False)

    def post(path, body):
        ts = str(int(time.time()))
        return c.post(path, content=body, headers={"X-Forwarded-Email": "sp-fta@example", "X-KB-Timestamp": ts,
                                                    "X-KB-Signature": sign(KEY.encode(), ts, body)})
    for b in (b"notjson", b"[]", b"{}", b'{"user":1,"question":"x"}', b'{"user":"u","question":"x","files":[{"name":"a"}]}'):
        assert post("/api/read", b).status_code == 400, b
    for b in (b"not json", b"{ }", b'{"context":5,"answer":"a"}', b'{"context":{},"answer":3}'):  # distinct from the read bodies: a repeat is a replay
        assert post("/api/guard", b).status_code == 400, b


def test_non_ascii_signature_header_is_refused_not_a_500(tmp_path):
    c = TestClient(create_app(config(tmp_path), fetch=fetch), raise_server_exceptions=False)
    body = b'{"user":"u","question":"x"}'
    r = c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp-fta@example", "X-KB-Timestamp": str(int(time.time())),
                                                   "X-KB-Signature": "caf\xe9".encode("latin-1")})
    assert r.status_code == 403


def test_same_signed_request_twice_is_refused_the_second_time(tmp_path):
    c = client(tmp_path)
    body = b'{"user":"u","question":"ledger"}'
    ts = str(int(time.time()))
    h = {"X-Forwarded-Email": "sp-fta@example", "X-KB-Timestamp": ts, "X-KB-Signature": sign(KEY.encode(), ts, body)}
    assert c.post("/api/read", content=body, headers=h).status_code == 200
    assert c.post("/api/read", content=body, headers=h).status_code == 403


def test_pages_cannot_be_framed_and_map_keeps_its_own_policy(tmp_path):
    c = client(tmp_path)
    r = c.get("/settings")
    assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/api/health").headers["x-frame-options"] == "DENY"


def test_dev_identity_and_demo_pages_are_refused_in_a_deployed_app(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_DEV_IDENTITY", "anyone@x")
    c = client(tmp_path)
    assert c.get("/settings/api/state").status_code == 200  # local: the dev identity is honoured
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb-service")
    assert c.get("/settings/api/state").status_code == 401  # deployed: only the proxy's header counts
    monkeypatch.setenv("KB_DEMO_PAGES", str(tmp_path / "pages.json"))
    with pytest.raises(RuntimeError, match="local demo only"):
        service._fetch(tmp_path / "graph.db")


def test_read_refuses_an_oversized_body_and_bad_base64(tmp_path):
    from kb import service
    c = client(tmp_path)
    big = json.dumps({"user": "u1", "question": "x", "files": [{"name": "a.txt", "data_b64": "A" * (service.READ_BODY_MAX + 10)}]})
    assert c.post("/api/read", content=big, headers={"Content-Type": "application/json"}).status_code == 413
    assert call(c, "/api/read", {"user": "u1", "question": "q" * 2001}).status_code == 400
    assert call(c, "/api/read", {"user": "u1", "question": "ledger", "files": [{"name": "a.txt", "data_b64": "not base64!"}]}).status_code == 400
