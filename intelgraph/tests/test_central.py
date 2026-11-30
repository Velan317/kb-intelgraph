"""Central server: tokens, roles, per-user access lists, webhooks, the job worker, write-back
approval, and MCP over streamable HTTP as a real client (what LangGraph's MCP adapter uses)."""
import asyncio
import hashlib
import hmac
import json
import socket
import threading
import time

import pytest

from intelgraph import writeback
from intelgraph.config import load as load_cfg
from intelgraph.jobs import Jobs
from intelgraph.server import create_app
from intelgraph.users import Users
from tests.test_automation import ISSUES, make_repos

starlette_testclient = pytest.importorskip("starlette.testclient")


@pytest.fixture()
def central(tmp_path, monkeypatch):
    kit, pay = make_repos(tmp_path)
    (tmp_path / "issues.json").write_text(json.dumps(ISSUES))
    cfg_file = tmp_path / "intelgraph.toml"
    cfg_file.write_text(f'''db = "data/graph.db"
project_keys = ["PAY"]
[server]
users = "data/users.json"
poll_minutes = 0
[[repos]]
name = "kit"
path = "{kit}"
[[repos]]
name = "payments"
path = "{pay}"
github = "acme/payments"
[jira]
url = "https://acme.atlassian.net"
[writeback]
enabled = true
jira_project = "PAY"
confluence_space_id = "4242"
''')
    cfg = load_cfg(cfg_file)
    from intelgraph.cli import main
    assert main(["--config", str(cfg_file), "build", "--jira-json", str(tmp_path / "issues.json"), "--no-check-calls"]) == 0
    users = Users(cfg["server"]["users"])
    tokens = {"admin": users.add("ann", [], ["admin", "review", "approve"]),
              "reader": users.add("rob", ["code:payments", "jira:"], ["read"])}
    monkeypatch.setenv("INTELGRAPH_GITHUB_SECRET", "ghs")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "sls")
    monkeypatch.delenv("INTELGRAPH_TOKEN", raising=False)
    app = create_app(cfg, start_jobs=False)
    with starlette_testclient.TestClient(app) as client:
        yield {"client": client, "tokens": tokens, "cfg": cfg, "app": app, "kit": kit, "pay": pay}


def h(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_auth_roles_and_access_lists(central):
    c, t = central["client"], central["tokens"]
    assert c.get("/api/features").status_code == 401
    assert c.get("/api/features", headers=h("nope")).status_code == 401
    assert c.get("/api/node", params={"id": "repo:kit"}, headers=h(t["admin"])).status_code == 200
    assert c.get("/api/node", params={"id": "repo:kit"}, headers=h(t["reader"])).status_code == 404, "rob cannot see kit"
    rob = {n["id"] for n in c.get("/api/search", params={"q": "ledger"}, headers=h(t["reader"])).json()}
    ann = {n["id"] for n in c.get("/api/search", params={"q": "ledger"}, headers=h(t["admin"])).json()}
    assert any(i.startswith("file:kit:") for i in ann) and not any(i.startswith("file:kit:") for i in rob)
    r = c.post("/api/feedback", headers=h(t["reader"]), json={"src": "a", "dst": "b", "rel": "c", "verdict": "confirm"})
    assert r.status_code == 403, "read-only users cannot record verdicts"
    assert c.get("/api/jobs", headers=h(t["reader"])).status_code == 403
    assert c.get("/api/export", headers=h(t["reader"])).status_code == 403
    assert c.get("/api/export", headers=h(t["admin"])).content[:15] == b"SQLite format 3"
    assert c.get("/healthz").json()["ok"]
    spec = c.get("/openapi.json").json()
    assert "/api/impact" in spec["paths"] and spec["components"]["securitySchemes"]["bearer"]["scheme"] == "bearer"


def test_browser_cookie_sign_in_and_csrf(central):
    c, t = central["client"], central["tokens"]
    assert c.get("/").status_code == 401
    r = c.get(f"/?token={t['admin']}", follow_redirects=False)
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower()
    c.cookies.set("ig_token", t["admin"])
    assert c.get("/").status_code == 200
    body = {"src": "x", "dst": "y", "rel": "z", "verdict": "confirm"}
    assert c.post("/api/feedback", json=body).status_code == 403, "cookie POST needs the X-Intelgraph header"
    assert c.post("/api/feedback", json=body, headers={"X-Intelgraph": "1"}).status_code == 404  # unknown nodes
    c.cookies.clear()


def test_webhooks_verify_and_queue(central):
    c, jobs = central["client"], central["app"].state.jobs
    body = json.dumps({"ref": "refs/heads/main", "repository": {"full_name": "acme/payments"}}).encode()
    sig = "sha256=" + hmac.new(b"ghs", body, hashlib.sha256).hexdigest()
    assert c.post("/hooks/github", content=body, headers={"X-GitHub-Event": "push"}).status_code == 403
    assert c.post("/hooks/github", content=body, headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=0"}).status_code == 403
    r = c.post("/hooks/github", content=body, headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig})
    assert r.status_code == 202 and ("repo", "payments") in jobs.pending
    assert c.post("/hooks/jira", json={"issue": {"key": "PAY-7"}}).status_code == 403, "jira hook is off without its secret"
    ts = str(int(time.time()))
    sbody = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    ssig = "v0=" + hmac.new(b"sls", f"v0:{ts}:".encode() + sbody, hashlib.sha256).hexdigest()
    r = c.post("/hooks/slack", content=sbody, headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": ssig})
    assert r.json() == {"challenge": "abc"}


def test_jobs_apply_items_and_repo_rebuild(central, monkeypatch):
    cfg = central["cfg"]
    jobs = Jobs(cfg)
    issue = dict(ISSUES[0], fields=dict(ISSUES[0]["fields"], summary="Invoice CSV export v2"))
    monkeypatch.setattr("intelgraph.jira.fetch_issue", lambda url, key: issue)
    out = jobs.run(("items", [("jira", "PAY-7", False)]))
    assert out["items"] == ["updated PAY-7"]
    from intelgraph.store import Store
    s = Store(cfg["db"])
    assert s.node("feature:PAY-7")["label"] == "Invoice CSV export v2"
    s.close()
    out = jobs.run(("repo", "payments"))
    assert "code:payments" in out and out["history"]["at"]


def test_writeback_needs_approval(central, monkeypatch):
    c, t = central["client"], central["tokens"]
    ids = c.post("/api/drafts", headers=h(t["reader"]), json={"feature": "feature:PAY-7"}).json()["proposed"]
    assert ids, "anyone signed in may propose"
    assert c.post("/api/drafts/decide", headers=h(t["reader"]), json={"id": ids[0], "verdict": "approve"}).status_code == 403
    r = c.post("/api/drafts/decide", headers=h(t["admin"]), json={"id": ids[0], "verdict": "approve"}).json()
    assert r["status"] == "approved" and r["request"]["path"] in ("/rest/api/3/issue", "/wiki/api/v2/pages"), "write-back off: nothing sent"
    sent = []
    monkeypatch.setenv("INTELGRAPH_WRITEBACK", "1")
    monkeypatch.setenv("ATLASSIAN_WRITE_EMAIL", "bot@x")
    monkeypatch.setenv("ATLASSIAN_WRITE_TOKEN", "w")
    monkeypatch.setattr(writeback, "post_json", lambda url, body, headers, **kw: sent.append((url, body)) or {"key": "PAY-99"})
    if len(ids) > 1:
        r = c.post("/api/drafts/decide", headers=h(t["admin"]), json={"id": ids[1], "verdict": "approve"}).json()
        assert r == {"id": ids[1], "status": "published", "result": "PAY-99"}
        assert sent[0][0].startswith("https://acme.atlassian.net/") and sent[0][0].endswith(("/rest/api/3/issue", "/wiki/api/v2/pages"))
    assert c.post("/api/drafts/decide", headers=h(t["admin"]), json={"id": ids[0], "verdict": "reject"}).status_code == 400


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_mcp_over_http_respects_each_token(central):
    import uvicorn
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    port = _free_port()
    app = create_app(central["cfg"], start_jobs=False)  # an MCP session manager starts once per app
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    async def ask(token):
        async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp", headers=h(token)) as (r, w, _), \
                ClientSession(r, w) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            feats = (await session.call_tool("list_features", {})).content[0].text
            impact = (await session.call_tool("impact", {"node_id": "file:payments:payments/export.py"})).content[0].text
            found = (await session.call_tool("search", {"text": "ledger"})).content[0].text
            return tools, feats, impact, found
    try:
        tools, feats, impact, found = asyncio.run(ask(central["tokens"]["admin"]))
        assert {"feature_card", "impact", "owners", "changes", "accuracy", "propose_drafts", "review_queue"} <= tools
        assert "feature:PAY-7" in feats and "files" in impact
        _, _, _, rob_found = asyncio.run(ask(central["tokens"]["reader"]))
        assert "file:kit:" in found and "file:kit:" not in rob_found, "MCP applies the caller's access list"
        with pytest.raises(Exception):
            asyncio.run(ask("bad-token"))
    finally:
        server.should_exit = True
        th.join(timeout=5)
