"""End to end, per-person access (KB_PERSON_ACCESS=1): two people ask the same questions through the console and the signed
agent API, and each gets pages, code, commits, tickets, system-name hints and clarifying questions only from their own set.
Fakes for Atlassian and the code host: no network, no browser."""
import hashlib
import json
import re
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from kb import confluence_connector as cc, local_models, shared_read, web_map
from kb.service import Config, create_app, sign
from kb.settings_store import SettingsStore, clean_source

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
SITE = "https://example.atlassian.net"
A = {"X-Forwarded-Email": "a@x", "X-KB-Console": "1"}
B = {"X-Forwarded-Email": "b@x", "X-KB-Console": "1"}
C = {"X-Forwarded-Email": "c@x", "X-KB-Console": "1"}
ATLASSIAN = {"tok-a": ({"ASP"}, {"AP"}), "tok-b": ({"BSP"}, {"BP"})}  # token -> (spaces, projects) it can list
OWNER = {"tok-a": "a@x", "tok-b": "b@x"}
REPOS = {"pat-a": ["acme/alpha-svc"], "pat-b": ["acme/beta-svc"]}
OPENS = {"tok-a": {"11"}, "tok-b": {"21"}}  # pages each token can open: B cannot open 22 (a page restriction inside BSP)
PAGES = {"11": "Alpha Retry Design", "21": "Beta Retry Design", "22": "Beta Restricted Retry Notes"}
TICKETS = {"tok-a": ["AP-1", "BP-1"], "tok-b": ["BP-1"]}  # A's live search also returns BP-1: the rule must still drop it
A_ONLY = ["Alpha Retry Design", "Alpha retry backoff commit", "alpha-svc", "AP-1"]
B_ONLY = ["Beta Retry Design", "Beta retry backoff commit", "beta-svc", "BP-1", "BP-9"]
NOBODY = ["Beta Restricted Retry Notes", "gamma-local", "gamma_retry", "retrylib"]
Q = "retry backoff design"


def build(tmp_path):
    from intelgraph.store import Store
    checkout = tmp_path / "gamma"
    checkout.mkdir()
    (checkout / "g.py").write_text("def gamma_retry():\n    return 'retry backoff'\n")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    s = Store(tmp_path / "graph.db")
    for repo, who in (("alpha-svc", "Alpha"), ("beta-svc", "Beta")):
        acl = f"code:{repo}"
        s.add_node(f"repo:{repo}", "repo", repo, acl=acl, remote=f"acme/{repo}", head="h")
        s.add_node(f"file:{repo}:retry.py", "file", "retry.py", text="retry.py", acl=acl, repo=repo, source_file="retry.py")
        s.add_node(f"code:{repo}:retry", "function", f"retry_{who.lower()}", text=f"retry_{who.lower()} backoff", acl=acl, repo=repo,
                   source_file="retry.py", line=1)
        s.add_node(f"git:{repo}:c", "commit", f"{who} retry backoff commit", text=f"{who} retry backoff commit", acl=acl, repo=repo,
                   author="Dev", date="2026-12-01")
        s.add_edge(f"file:{repo}:retry.py", f"code:{repo}:retry", "contains")
        s.add_edge(f"git:{repo}:c", f"file:{repo}:retry.py", "touches")
        s.add_edge(f"code:{repo}:retry", "module:retrylib", "imports")
    s.add_node("repo:gamma-local", "repo", "gamma-local", acl="code:gamma-local", path=str(checkout))  # a checkout, no code-host name
    s.add_node("file:gamma-local:g.py", "file", "g.py", acl="code:gamma-local", repo="gamma-local", source_file="g.py")
    s.add_node("code:gamma-local:g", "function", "gamma_retry", acl="code:gamma-local", repo="gamma-local", source_file="g.py", line=1)
    s.add_edge("file:gamma-local:g.py", "code:gamma-local:g", "contains")
    for pid, title in PAGES.items():
        space = "ASP" if pid == "11" else "BSP"
        s.add_node(f"conf:{pid}", "page", title, text=title, acl=f"confluence:{space}", page_id=pid, space=space)
    s.add_node("jira:AP-1", "story", "Alpha retry ticket", text="Alpha retry ticket", acl="jira:AP", key="AP-1")
    s.add_node("jira:BP-1", "story", "Beta retry ticket", text="Beta retry ticket", acl="jira:BP", key="BP-1")
    s.add_node("jira:BP-9", "issue", "BP-9", stub=True)  # a placeholder: gets jira:BP from its id
    s.add_node("module:retrylib", "module", "retrylib", stub=True)  # shared by both repos: no acl, so no per-person list shows it
    s.add_edge("git:alpha-svc:c", "jira:AP-1", "mentions")
    s.add_edge("git:beta-svc:c", "jira:BP-1", "mentions")
    s.add_edge("git:beta-svc:c", "jira:BP-9", "mentions")
    s.add_edge("conf:11", "code:alpha-svc:retry", "names_code")
    s.add_edge("conf:21", "code:beta-svc:retry", "names_code")
    s.add_edge("conf:22", "code:beta-svc:retry", "names_code")
    s.commit()
    s.close()


def token_of(path) -> str | None:
    try:
        return json.loads(Path(path).read_text())["tokens"]["access_token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    build(tmp_path)
    for k in ("DATABRICKS_APP_NAME", "KB_LLM", "KB_DEMO_PAGES", "KB_SHARED_READ"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("KB_PERSON_ACCESS", "1")
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "hash")
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0 for _ in texts])
    monkeypatch.setattr(local_models, "nearest_pages", lambda q, n=30: ["21", "22", "11"])  # whole-map ids, as a vector pick gives
    asked: list = []  # (token, page ids) per fetch by id
    checks: list = []  # (token, tool) per call on a person's Atlassian session

    async def by_ids(ids, tok):
        asked.append((token_of(tok), list(ids)))
        return [{"id": i, "title": PAGES[i], "url": f"https://x/wiki/{i}", "body": f"{PAGES[i]}: retry backoff is 3 seconds."}
                for i in ids if i in OPENS.get(token_of(tok), ())]

    async def search(q, max_pages=10, token_file=None):
        tok = token_of(token_file)
        if tok is None:  # what the OAuth client does without a token: the console's hook hands the sign-in URL to the page
            if hooks := cc.SIGN_IN.get():
                await hooks["redirect_handler"]("https://auth.invalid/authorize?state=s-c&scope=everything")
            raise cc.SignInRequired("no token")
        return {"pages": await by_ids(sorted(OPENS[tok]), token_file)}

    async def tickets(words, tok):
        return [{"key": k, "text": "retry backoff"} for k in TICKETS.get(token_of(tok), [])], None
    monkeypatch.setattr(cc, "fetch_by_ids", by_ids)
    monkeypatch.setattr(cc, "fetch_pages", search)
    monkeypatch.setattr(cc, "search_tickets", tickets)

    @asynccontextmanager
    async def atlassian(token_file):
        tok = token_of(token_file)

        async def call(tool, args):
            if tool == "getAccessibleAtlassianResources":
                return {"data": {"resources": [{"cloudId": "c1", "url": SITE}]}}
            checks.append((tok, tool))
            if tool == "searchConfluence":  # the map's page check: only pages this token can open come back (CQL id in (...))
                return {"data": {"results": [{"content": {"id": i}} for i in re.findall(r"\d+", args["cql"]) if i in OPENS[tok]]}}
            if tool == "searchJiraIssuesUsingJql":
                return {"data": {"issues": [{"key": k} for k in re.findall(r"[A-Z]+-\d+", args["jql"])]}}
            spaces, projects = ATLASSIAN[tok]
            if args["name"] == "listConfluenceSpaces":
                return {"data": {"results": [{"key": k} for k in spaces], "_links": {}}}
            return {"data": {"values": [{"key": k} for k in projects], "isLast": True}}
        yield call
    monkeypatch.setattr(web_map, "_atlassian", atlassian)

    def github(request):
        pat = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "octo-" + pat[-1]})
        return httpx.Response(200, json=[{"full_name": r, "permissions": {"pull": True}} for r in REPOS.get(pat, [])])
    monkeypatch.setattr(web_map, "TRANSPORT", httpx.MockTransport(github))

    def me(request):
        tok = request.headers["authorization"].removeprefix("Bearer ")
        return httpx.Response(200, json={"email": OWNER[tok]}) if tok in OWNER else httpx.Response(401, json={})
    shared_read.OWNERS.clear()
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(me))
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@x": "intake-agent"})})
    with TestClient(create_app(cfg)) as c:
        store = SettingsStore(tmp_path / "settings")
        store.save("atlassian", clean_source("atlassian", {"url": SITE, "email": "svc@example.com"}))
        store.save("confluence", clean_source("confluence", {"spaces": ["ASP", "BSP"], "titles_open": True}))
        store.save("jira", clean_source("jira", {"jql": "project in (AP, BP)", "titles_open": True}))
        c.asked, c.data, c.checks = asked, tmp_path, checks
        for headers, tok, pat in ((A, "tok-a", "pat-a"), (B, "tok-b", "pat-b")):
            user = headers["X-Forwarded-Email"]
            (tmp_path / "console-tokens" / f"{hashlib.sha256(user.encode()).hexdigest()[:32]}.json").write_text(
                json.dumps({"tokens": {"access_token": tok, "token_type": "Bearer"}}))
            assert c.post("/console/api/code-token", json={"token": pat}, headers=headers).json()["ok"] is True
        yield c


def ask(c, headers, q=Q):
    r = c.post("/console/api/ask", json={"question": q}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json(), r.text


def read(c, user, token=None, q=Q):
    body = json.dumps({"user": user, "question": q, **({"atlassian_token": {"access_token": token}} if token else {})}).encode()
    ts = str(int(time.time()))
    return c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp@x", "X-KB-Timestamp": ts, "X-KB-Signature": sign(b"k", ts, body)})


def only(text, mine, theirs):
    for s in theirs + NOBODY:
        assert s not in text, s
    assert any(s in text for s in mine), mine


def test_two_people_get_only_their_own_through_the_console_and_the_agent_api(env):
    a, a_text = ask(env, A)
    assert [s["title"] for s in a["retrieval"]["sources"]][0] == "Alpha Retry Design"
    assert a["related"]["changes"] and {x["repo"] for x in a["related"]["changes"]} == {"alpha-svc"}
    only(a_text, A_ONLY, B_ONLY)
    assert all(set(ids) <= {"11"} for tok, ids in env.asked)  # no other space's page id was even asked for
    audit = "".join(p.read_text() for p in env.data.glob("audit-*.jsonl"))
    only(audit, ["Alpha Retry Design"], B_ONLY)
    env.asked.clear()

    b, b_text = ask(env, B)
    assert [s["title"] for s in b["retrieval"]["sources"]][0] == "Beta Retry Design"
    only(b_text, B_ONLY, A_ONLY)  # incl. the restricted page the map picked for B but B's live fetch did not return
    assert {i for _, ids in env.asked for i in ids} <= {"21", "22"}

    for headers, mine, theirs in ((A, "alpha-svc", "beta-svc"), (B, "beta-svc", "alpha-svc")):
        vague, text = ask(env, headers, "tell me about retry")  # clarifying choices: the person's own repositories only
        assert theirs not in text
        # system-name hints: the other person's system exists nowhere for this person, their own is recognised
        unknown, _ = ask(env, headers, f"i want to add a retry feature to my {theirs.replace('-', ' ')}")
        own, _ = ask(env, headers, f"i want to add a retry feature to my {mine.replace('-', ' ')}")
        assert unknown["subject"] == "" and own["subject"] == mine.replace("-", " ")
        choices = [x["subject"] for x in (unknown.get("clarify") or {}).get("choices", [])]
        assert theirs not in choices and {x["repo"] for x in unknown["related"]["changes"]} <= {mine}

    r = read(env, "a@x", "tok-a")
    assert r.status_code == 200
    j = r.json()
    assert j["context"]["sources"][0]["title"] == "Alpha Retry Design"
    only(json.dumps(j), A_ONLY, B_ONLY)
    env.asked.clear()
    r = read(env, "b@x", "tok-a")  # an agent naming B with A's token
    assert r.status_code == 403 and not env.asked
    r = read(env, "b@x")  # naming B with no token at all
    assert r.status_code == 401 and r.json()["error"] == "sign_in_required" and not env.asked
    assert not list((env.data / "tokens").glob("*.json"))  # no token file stays behind


def test_no_sign_in_gets_nothing_from_the_map_and_a_sign_in_link(env):
    r = env.post("/console/api/ask", json={"question": Q}, headers=C)
    assert r.status_code == 200 and "sign_in" in r.json()
    scope = parse_qs(urlparse(r.json()["sign_in"]).query)["scope"][0].split()
    assert "search:jira:agent-interface" in scope and not any("write" in x or "delete" in x for x in scope)
    for s in A_ONLY + B_ONLY + NOBODY:
        assert s not in r.text, s
    assert not env.asked  # no page id from the map was fetched for nobody


def test_placeholders_follow_their_source_and_shared_read_cannot_start(env, tmp_path, monkeypatch):
    from intelgraph import query
    from intelgraph.store import Store
    s = Store(env.data / "graph.db")
    assert s.node("jira:BP-9")["acl"] == "jira:BP" and s.node("module:retrylib")["acl"] == ""
    token = query.ALLOW.set(("code:alpha-svc", "code:beta-svc", "jira:BP"))
    try:
        assert query.allowed(s.node("jira:BP-9")) and not query.allowed(s.node("module:retrylib"))
    finally:
        query.ALLOW.reset(token)
    assert query.allowed(s.node("module:retrylib"))  # no list (local open mode): shown as before
    s.close()
    monkeypatch.setenv("KB_SHARED_READ", "1")
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path / "other"), "KB_AGENT_PRINCIPALS": json.dumps({"sp@x": "intake-agent"})})
    with pytest.raises(RuntimeError, match="KB_SHARED_READ"):
        create_app(cfg)


def test_map_hides_a_restricted_page_inside_a_listed_space(env):
    # B lists space BSP, but page 22 there is restricted: B's own token cannot open it, so no map route names it.
    assert "Beta Restricted Retry Notes" not in env.get("/map/api/search", params={"q": "Restricted"}, headers=B).text
    assert env.get("/map/api/node", params={"id": "conf:22"}, headers=B).status_code == 404
    graph = env.get("/map/api/graph", headers=B).text
    assert "Beta Restricted Retry Notes" not in graph and "Beta Retry Design" in graph and "BP-1" in graph
    node = env.get("/map/api/node", params={"id": "file:beta-svc:retry.py"}, headers=B)  # its neighbours: page 21, never 22
    assert node.status_code == 200 and "conf:21" in node.text and "conf:22" not in node.text
    assert env.get("/map/api/node", params={"id": "conf:21"}, headers=B).status_code == 200
    assert all(tok == "tok-b" for tok, _ in env.checks)  # only B's own token was asked
    n = len(env.checks)
    env.get("/map/api/graph", headers=B)
    assert len(env.checks) == n  # confirmed once, reused within the expiry
    env.post("/console/api/sign-out", headers=B)
    assert "Beta Retry Design" not in env.get("/map/api/graph", headers=B).text  # no sign-in: nothing confirmed, nothing shown


def test_retrieval_loop_offers_and_opens_only_the_persons_own(env, monkeypatch):
    """The model of kb.agentic.explore is shown map titles and opens items: per person, both stay inside their own set (page
    22 is in B's space but B's token cannot open it, so its title is never offered)."""
    from kb import agentic
    views = []

    def model(system, user, max_tokens=400):  # a model that opens everything it is offered
        views.append(user)
        return "OPEN " + ", ".join(re.findall(r"^([pc]\d+) ", user, re.M)) + "\nDONE"
    monkeypatch.setattr(agentic, "_loop_chat", lambda: model)
    monkeypatch.setenv("KB_LOOP_ROUNDS", "3")  # the loop is opt-in (default off)
    for headers, mine, theirs, ids in ((A, A_ONLY, B_ONLY, {"11"}), (B, B_ONLY, A_ONLY, {"21", "22"})):
        views.clear()
        env.asked.clear()
        _, text = ask(env, headers)
        assert views and any(s in views[0] for s in mine)
        for s in theirs + NOBODY:
            assert s not in "".join(views) and s not in text, s
        assert {i for _, got in env.asked for i in got} <= ids
