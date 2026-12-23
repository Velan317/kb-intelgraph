"""Per-person map access: each person sees only what their own Atlassian sign-in and code-host token can see."""
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kb import web_map
from kb.service import Config, create_app
from kb.settings_store import SettingsStore, clean_source
from test_map_visibility import build_graph, no_fetch

SITE = "https://example.atlassian.net"
A = {"X-Forwarded-Email": "a@x", "X-KB-Console": "1"}
B = {"X-Forwarded-Email": "b@x", "X-KB-Console": "1"}
C = {"X-Forwarded-Email": "c@x", "X-KB-Console": "1"}
SEES = {"tok-a": ({"OPEN"}, {"OPN"}), "tok-b": ({"SECR"}, {"SEC"})}  # Atlassian token -> (spaces, projects)
REPOS = {"pat-a": ["acme/r1"], "pat-b": ["acme/other"]}  # code-host token -> repositories it can read
A_ONLY = ["Open Overview Page", "Open Ticket Title", "a.py"]
B_ONLY = ["Quartz Spec Page", "Hidden Ticket Title", "Zebra Quartz Migration"]
NEVER = ["Prefix Sibling Title"]  # jira:SECX: nobody's project (and "SEC" must not admit "SECX")


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """No test here may start an interactive sign-in or open a browser."""
    from kb import confluence_connector as cc

    def refuse(*a, **k):
        raise AssertionError("a browser sign-in was started")
    monkeypatch.setattr("webbrowser.open", refuse)
    monkeypatch.setattr(cc, "_open_browser", refuse)
    monkeypatch.setattr(cc, "_wait_for_callback", refuse)


@pytest.fixture
def env(tmp_path, monkeypatch):
    build_graph(tmp_path / "graph.db")
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    monkeypatch.setenv("KB_PERSON_ACCESS", "1")
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    calls = {"atlassian": [], "code": []}

    @asynccontextmanager
    async def fake_atlassian(token_file):
        tok = json.loads(Path(token_file).read_text())["tokens"]["access_token"]

        async def call(tool, args):
            if args.get("name") == "listConfluenceSpaces":  # one per access lookup (the page check is counted apart)
                calls["atlassian"].append(tok)
            if tool == "getAccessibleAtlassianResources":
                return {"data": {"resources": [{"cloudId": "c1", "url": "https://elsewhere.atlassian.net" if tok == "tok-other" else SITE}]}}
            if tok == "tok-broken":
                raise RuntimeError("tool failed")
            if tok == "tok-slow":
                await asyncio.sleep(5)
            if tool == "searchConfluence":  # the page check: every page in a space the token lists opens for it
                return {"data": {"results": [{"content": {"id": i}} for i in re.findall(r"\d+", args["cql"])]}}
            if tool == "searchJiraIssuesUsingJql":
                return {"data": {"issues": [{"key": k} for k in re.findall(r"[A-Z]+-\d+", args["jql"])]}}
            spaces, projects = SEES[tok]
            if args["name"] == "listConfluenceSpaces":
                return {"data": {"results": [{"key": k} for k in spaces], "_links": {}}}
            return {"data": {"values": [{"key": k} for k in projects], "isLast": True}}
        yield call
    monkeypatch.setattr(web_map, "_atlassian", fake_atlassian)

    def github(request: httpx.Request) -> httpx.Response:
        pat = request.headers["authorization"].removeprefix("Bearer ")
        calls["code"].append(pat)
        if pat not in REPOS:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": f"octo-{pat[-1]}"})
        return httpx.Response(200, json=[{"full_name": r, "permissions": {"pull": True}} for r in REPOS[pat]])
    monkeypatch.setattr(web_map, "TRANSPORT", httpx.MockTransport(github))
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "intake-agent"})})
    with TestClient(create_app(cfg, fetch=no_fetch)) as c:
        c.store = SettingsStore(tmp_path / "settings")
        c.store.save("atlassian", clean_source("atlassian", {"url": SITE, "email": "svc@example.com"}))
        c.store.save("confluence", clean_source("confluence", {"spaces": ["OPEN", "SECR"], "titles_open": True}))
        c.store.save("jira", clean_source("jira", {"jql": "project = X", "titles_open": True}))
        c.calls, c.data = calls, tmp_path
        yield c


def sign_in(c, headers, token):
    """The person's console Atlassian token file, as the OAuth sign-in leaves it."""
    user = headers["X-Forwarded-Email"]
    path = c.data / "console-tokens" / f"{hashlib.sha256(user.encode()).hexdigest()[:32]}.json"
    path.write_text(json.dumps({"tokens": {"access_token": token, "token_type": "Bearer"}}))


def save_pat(c, headers, pat):
    assert c.post("/console/api/code-token", json={"token": pat}, headers=headers).json() == {"ok": True, "login": f"octo-{pat[-1]}"}


def code_file(c, headers):
    user = headers["X-Forwarded-Email"]
    return c.data / "console-tokens" / f"{hashlib.sha256(user.encode()).hexdigest()[:32]}.code.json"


def seen(c, headers) -> str:
    ids = ["conf:1", "conf:2", "jira:OPN-1", "jira:SEC-1", "jira:SEC-2", "jira:SECX-1", "feature:SEC-1", "feature:OPN-1",
           "file:r1:a.py", "code:r1:f", "repo:r1"]
    out = [c.get("/map/api/graph", headers=headers).text, c.get("/map/api/repos", headers=headers).text,
           c.get("/map/api/graph", params={"repo": "r1"}, headers=headers).text]
    for q in ("Open", "Quartz", "Hidden", "Zebra", "Prefix", "run", "a.py"):
        out.append(c.get("/map/api/search", params={"q": q}, headers=headers).text)
        out.append(c.get("/map/api/search", params={"q": q, "repo": "r1"}, headers=headers).text)
    for i in ids:
        for name in ("node", "expand", "impact"):
            out.append(c.get(f"/map/api/{name}", params={"id": i}, headers=headers).text)
        for j in ids:
            out.append(c.get("/map/api/path", params={"a": i, "b": j}, headers=headers).text)
    return "\n".join(out)


def test_two_people_see_only_their_own(env):
    sign_in(env, A, "tok-a")
    save_pat(env, A, "pat-a")
    sign_in(env, B, "tok-b")
    save_pat(env, B, "pat-b")  # reads repositories, but not r1
    a, b = seen(env, A), seen(env, B)
    for s in A_ONLY:
        assert s in a and s not in b, s
    for s in B_ONLY:
        assert s in b and s not in a, s
    for s in NEVER:
        assert s not in a and s not in b
    assert env.get("/map/api/node", params={"id": "conf:2"}, headers=A).status_code == 404
    assert env.get("/map/api/node", params={"id": "file:r1:a.py"}, headers=B).status_code == 404


def test_no_token_sees_nothing(env):
    text = seen(env, C)
    for s in A_ONLY + B_ONLY + NEVER + ["run"]:
        assert s not in text, s
    assert env.calls == {"atlassian": [], "code": []}  # nothing to look up: no call at all


def test_failed_slow_or_foreign_lookups_show_nothing(env, monkeypatch, caplog):
    monkeypatch.setattr(web_map, "LOOKUP_TIMEOUT", 0.2)
    caplog.set_level(logging.WARNING)
    for headers, tok in ((A, "tok-broken"), (B, "tok-slow"), (C, "tok-other")):
        sign_in(env, headers, tok)
        code_file(env, headers).write_text(json.dumps({"token": "pat-revoked", "login": "x"}))  # revoked after saving: 401 now
        text = seen(env, headers)
        for s in A_ONLY + B_ONLY + NEVER:
            assert s not in text, (tok, s)
    assert "pat-revoked" not in caplog.text and "tok-" not in caplog.text  # failures are logged by type only


def test_cached_list_is_per_person_and_expires(env, monkeypatch):
    sign_in(env, A, "tok-a")
    sign_in(env, B, "tok-b")
    assert "Open Overview Page" in seen(env, A)
    assert env.calls["atlassian"] == ["tok-a"]  # one lookup for every route A called
    text = seen(env, B)
    assert "Open Overview Page" not in text and "Quartz Spec Page" in text  # never A's cached list
    assert env.calls["atlassian"] == ["tok-a", "tok-b"]
    sign_in(env, A, "tok-b")  # A's rights change at the source: kept until expiry or sign-out
    assert "Open Overview Page" in seen(env, A) and env.calls["atlassian"] == ["tok-a", "tok-b"]
    monkeypatch.setattr(web_map, "PERSON_TTL", 0)  # every entry expires at once: C is looked up on each request
    sign_in(env, C, "tok-a")
    assert "Open Overview Page" in env.get("/map/api/search", params={"q": "Open"}, headers=C).text
    sign_in(env, C, "tok-b")
    assert "Open Overview Page" not in env.get("/map/api/search", params={"q": "Open"}, headers=C).text
    assert env.calls["atlassian"][-2:] == ["tok-a", "tok-b"]
    monkeypatch.setattr(web_map, "PERSON_TTL", 300)
    env.post("/console/api/sign-out", headers=A)
    text = seen(env, A)
    for s in A_ONLY + B_ONLY:
        assert s not in text, s


def test_admin_switch_still_bounds_everyone(env):
    sign_in(env, A, "tok-a")
    save_pat(env, A, "pat-a")
    env.store.save("confluence", clean_source("confluence", {"spaces": ["OPEN", "SECR"]}))  # admin closes Confluence
    text = seen(env, A)
    assert "Open Overview Page" not in text and "Open Ticket Title" in text and "a.py" in text


def test_code_token_is_private_and_removable(env):
    save_pat(env, A, "pat-a")
    state = env.get("/console/api/state", headers=A)
    assert state.json()["code_token"] is True and "pat-a" not in state.text
    assert env.get("/console/api/state", headers=B).json()["code_token"] is False
    files = list((env.data / "console-tokens").glob("*.code.json"))
    assert len(files) == 1 and stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
    assert "a.py" in seen(env, A)
    bad = env.post("/console/api/code-token", json={"token": "has space"}, headers=A)
    assert bad.status_code == 400 and "has space" not in bad.text
    assert env.post("/console/api/code-token", json={"token": "x"}).status_code == 403  # no console header
    env.post("/console/api/code-token/remove", headers=A)
    assert not files[0].exists() and "a.py" not in seen(env, A)


def test_deployed_app_always_enforces(env, monkeypatch):
    monkeypatch.delenv("KB_PERSON_ACCESS")
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    text = seen(env, C)
    assert "Open Overview Page" not in text and "a.py" not in text
    monkeypatch.delenv("DATABRICKS_APP_NAME")
    assert "Open Overview Page" in seen(env, C)  # local, no switch: open as before


def test_listings_are_paged_and_fail_on_their_own():
    pages = {None: (["ONE"], "/wiki/api/v2/spaces?limit=250&cursor=abc"), "abc": (["TWO"], None)}

    async def call(tool, args):
        if tool == "getAccessibleAtlassianResources":
            return {"data": {"resources": [{"cloudId": "c1", "url": SITE + "/"}]}}
        if args["name"] == "listConfluenceSpaces":
            keys, nxt = pages[args["inputs"].get("cursor")]
            return {"data": {"results": [{"key": k} for k in keys], "_links": {"next": nxt} if nxt else {}}}
        raise RuntimeError("no Jira scope")
    spaces, projects = asyncio.run(web_map.atlassian_keys(call, SITE))
    assert spaces == {"ONE", "TWO"} and projects == frozenset()


def test_code_listing_is_paged(monkeypatch):
    def github(request):
        page = int(request.url.params["page"])
        n = 100 if page == 1 else 1
        return httpx.Response(200, json=[{"full_name": f"Acme/R{page}-{i}", **({"permissions": {"pull": True}} if i else {})}
                                         for i in range(n)])
    monkeypatch.setattr(web_map, "TRANSPORT", httpx.MockTransport(github))
    repos = asyncio.run(web_map.code_repos("pat"))
    assert len(repos) == 99 and "acme/r1-1" in repos and "acme/r1-0" not in repos  # no permissions field: not readable


def test_real_lookup_never_signs_in_or_calls_out_without_a_token(tmp_path, monkeypatch):
    from kb import confluence_connector as cc
    real_atlassian = web_map._atlassian

    def no_network(*a, **k):
        raise AssertionError("network call without a stored token")
    monkeypatch.setattr(web_map, "_atlassian", no_network)
    monkeypatch.setattr(web_map, "code_repos", no_network)
    (tmp_path / "t.json").write_text(json.dumps({"client": {"redirect_uris": []}}))  # registered, never signed in
    got = asyncio.run(web_map.lookup(tmp_path / "t.json", tmp_path / "t.code.json", SITE))
    assert got == (frozenset(), frozenset(), frozenset())
    monkeypatch.setattr(web_map, "_atlassian", real_atlassian)  # keeps the autouse browser guard in place
    seen_kw = {}

    def auth(token_file, **kw):  # the real session wrapper: a stored token never gets an interactive sign-in
        seen_kw.update(kw)
        raise RuntimeError("stop before any network")
    monkeypatch.setattr(cc, "_auth", auth)
    (tmp_path / "t.json").write_text(json.dumps({"tokens": {"access_token": "expired", "token_type": "Bearer"}}))
    got = asyncio.run(web_map.lookup(tmp_path / "t.json", tmp_path / "t.code.json", SITE))
    assert got == (frozenset(), frozenset(), frozenset())
    assert seen_kw["redirect_handler"] is cc._refuse_sign_in


def _add(env, rows):
    db = sqlite3.connect(env.data / "graph.db")
    for sql, args in rows:
        db.execute(sql, args)
    db.commit()
    db.close()


def test_graph_notes_and_counts_name_no_hidden_repository(env):
    _add(env, [("INSERT OR REPLACE INTO meta VALUES ('notes', ?)", (json.dumps(["secret-payments: 3 unresolved", "r1: 1 unresolved"]),)),
               ("INSERT OR REPLACE INTO meta VALUES ('notes_by_repo', ?)",
                (json.dumps({"secret-payments": ["secret-payments: 3 unresolved"], "r1": ["r1: 1 unresolved"]}),))])
    r = env.get("/map/api/graph", headers=C)  # no credential: no node, and no other repository's name or edge count
    assert r.json()["nodes"] == [] and r.json()["notes"] == [] and "secret-payments" not in r.text and "edges_unplaced" not in r.json()
    save_pat(env, A, "pat-a")
    assert env.get("/map/api/graph", headers=A).json()["notes"] == ["r1: 1 unresolved"]


def test_impact_of_a_hidden_id_is_not_found(env):
    _add(env, [("INSERT INTO nodes (id, kind, label, text, acl, attrs) VALUES (?,?,?,?,?,?)", row) for row in (
        ("repo:h", "repo", "h", "", "code:h", json.dumps({"remote": "acme/hidden"})),
        ("file:h:x.py", "file", "x.py", "", "code:h", json.dumps({"repo": "h", "source_file": "x.py"})),
        ("code:h:g", "function", "g", "", "code:h", json.dumps({"repo": "h", "source_file": "x.py", "line": 1})))]
        + [("INSERT INTO edges VALUES (?,?,?,?,?,?)", ("file:h:x.py", "code:h:g", "contains", "EXTRACTED", 1.0, "")),
           ("INSERT INTO edges VALUES (?,?,?,?,?,?)", ("code:r1:f", "code:h:g", "calls", "EXTRACTED", 1.0, ""))])
    save_pat(env, A, "pat-a")
    for i in ("file:h:x.py", "file:h:nope.py", "code:h:g"):
        assert env.get("/map/api/impact", params={"id": i}, headers=A).status_code == 404, i
    assert env.get("/map/api/impact", params={"id": "file:r1:a.py"}, headers=A).status_code == 200


def test_identity_is_one_spelling_everywhere(env):
    sign_in(env, A, "tok-a")  # the token file of "a@x"
    shouted = {"X-Forwarded-Email": "  A@X ", "X-KB-Console": "1"}
    assert "Open Overview Page" in env.get("/map/api/search", params={"q": "Open"}, headers=shouted).text
    save_pat(env, shouted, "pat-a")
    assert code_file(env, A).exists() and env.get("/console/api/state", headers=A).json()["code_login"] == "octo-a"


def test_per_person_mode_never_signs_in_interactively(tmp_path, monkeypatch):
    from kb import confluence_connector as cc
    monkeypatch.delenv("KB_NONINTERACTIVE", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.setenv("KB_PERSON_ACCESS", "1")
    assert cc._auth(tmp_path / "t.json").context.redirect_handler is cc._refuse_sign_in  # /api/read's fetches: never a browser
    monkeypatch.delenv("KB_PERSON_ACCESS")
    assert cc._interactive()  # local open mode, one person at their own machine: as before
