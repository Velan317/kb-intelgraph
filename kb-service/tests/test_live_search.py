"""Live search only (nothing stored): model-written searches, the ticket text search, the code search."""
import asyncio
import sys
from pathlib import Path

from kb import agentic
from kb.intelgraph_fetch import graph_first, ticket_seeds

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
TOK = Path("/nonexistent/token.json")
PAGES = {"1": "Delivery Retry Policy", "2": "Tenant Rate Limiting", "3": "Quiet Hours"}


def _search(log):
    async def search(q, n, tok):
        log.append((q, n, tok))
        hit = {"throttling": "1", "rate limit": "2", "do not disturb": "3"}
        return {"pages": [{"id": i, "title": PAGES[i], "body": "b"} for k, i in hit.items() if k in q][:n]}
    return search


async def _no_locate(q, live=None):
    return {"pages": [], "code": [], "changes": [], "issues": [], "live_seen": live}


async def _by_ids(ids, tok):
    return []


def test_model_written_searches_widen_the_page_search_and_fall_back_without_a_model(monkeypatch):
    monkeypatch.setenv("KB_MODEL_SEARCHES", "1")  # opt-in
    log = []
    asked = agentic.searches(lambda system, user, max_tokens: "1. rate limit tenant\n- do not disturb\nadd throttling feature")
    out = asyncio.run(graph_first(_no_locate, _by_ids, _search(log), rewrite=asked, nearest=lambda q: [])("add throttling feature", 10, TOK))
    assert [q for q, _, _ in log] == ["add throttling feature", "rate limit tenant", "do not disturb"]  # the request itself is not repeated
    assert all(tok == TOK for _, _, tok in log)  # every search under the person's token
    assert [p["title"] for p in out["pages"]][0] == "Delivery Retry Policy" and {"Tenant Rate Limiting", "Quiet Hours"} <= {p["title"] for p in out["pages"]}
    assert [p.get("live", False) for p in out["pages"]] == [False, True, True]  # pages only a model search found: never cached
    assert out["live"]["queries"] == ["rate limit tenant", "do not disturb"]

    def broken(system, user, max_tokens):
        raise RuntimeError("model down")
    monkeypatch.delenv("KB_LLM", raising=False)
    for rewrite in (agentic.searches(broken), agentic.searches()):  # model error; no model configured (not called at all)
        log.clear()
        out = asyncio.run(graph_first(_no_locate, _by_ids, _search(log), rewrite=rewrite, nearest=lambda q: [])("add throttling feature", 10, TOK))
        assert [q for q, _, _ in log] == ["add throttling feature"] and "queries" not in out["live"]


def test_live_ticket_search_seeds_the_lookup_and_says_when_it_cannot_run():
    issues = [{"key": "ORB-4", "text": "Duplicate suppression\nDrop a resent request within the dedupe window."},
              {"key": "ORB-9", "text": "Quiet hours\nHold pushes at night."}]
    seeds = ticket_seeds(issues, ["resend", "requests", "dedupe"])
    assert list(seeds) == ["jira:ORB-4"] and seeds["jira:ORB-4"][0] == 1.0 and seeds["jira:ORB-4"][1].startswith("text match")
    assert all("Drop a resent" not in str(v) for v in seeds.values())  # ids, scores and words only: no ticket text leaves

    seen = []

    async def locate(q, live=None):
        seen.append(live)
        return {"pages": [], "code": [], "changes": [], "issues": []}

    async def tickets(words, tok):
        assert tok == TOK  # the person's own token file, never a shared key
        return ticket_seeds(issues, words), None

    async def no_jira(words, tok):
        return {}, "not searched: this person's Atlassian sign-in does not include Jira"
    out = asyncio.run(graph_first(locate, _by_ids, _search([]), tickets=tickets, nearest=lambda q: [])("the dedupe window", 3, TOK))
    assert "jira:ORB-4" in seen[0] and out["live"]["notes"] == {}
    out = asyncio.run(graph_first(locate, _by_ids, _search([]), tickets=no_jira, nearest=lambda q: [])("the dedupe window", 3, TOK))
    assert out["live"]["seeds"] == {} and "Jira" in out["live"]["notes"]["tickets"]


def test_live_code_search_greps_the_checkout_and_points_at_map_nodes(tmp_path):
    from intelgraph import query
    from intelgraph.store import Store
    repo = tmp_path / "repo"
    (repo / "orbit").mkdir(parents=True)
    (repo / "orbit/dispatcher.py").write_text('"""Send."""\nX = 1\n\n\ndef send(key):\n    # drop a resent request inside the DEDUPE window\n    return key\n')
    s = Store(tmp_path / "g.db")
    s.add_node("repo:orbit", "repo", "orbit", path=str(repo))
    s.add_node("repo:far", "repo", "far", remote="acme/far")
    s.add_node("file:orbit:orbit/dispatcher.py", "file", "orbit/dispatcher.py", repo="orbit", source_file="orbit/dispatcher.py")
    for nid, kind, label, line in (("code:orbit:mod", "symbol", "dispatcher.py", 1), ("code:orbit:send", "function", "send()", 5)):
        s.add_node(nid, kind, label, repo="orbit", source_file="orbit/dispatcher.py", line=line)
        s.add_edge("file:orbit:orbit/dispatcher.py", nid, "contains")
    s.commit()
    before = s.db.execute("SELECT count(*), total(length(text)) FROM nodes").fetchone()
    seeds, note = query.grep(s, ["dedupe", "resent", "nowhere"])
    assert list(seeds) == ["code:orbit:send"] and seeds["code:orbit:send"][2] == ["dedupe", "resent"]  # the enclosing function, not the file
    assert note.startswith("code of 1 repositories not searched")  # the API-mapped repo is said not to be searched; the checkout was
    assert s.db.execute("SELECT count(*), total(length(text)) FROM nodes").fetchone() == before  # nothing written to the map


def test_ticket_search_without_a_jira_sign_in_opens_no_browser_and_no_connection(monkeypatch, tmp_path):
    import json
    import webbrowser

    from kb import confluence_connector as cc

    def boom(*a, **k):
        raise AssertionError("a request-time ticket search must never sign in or connect")
    monkeypatch.setattr(webbrowser, "open", boom)
    monkeypatch.setattr(cc, "streamable_http_client", boom)
    monkeypatch.setattr(cc, "create_mcp_http_client", boom)
    monkeypatch.setattr(cc, "_auth", boom)
    monkeypatch.delenv("KB_NONINTERACTIVE", raising=False)
    confluence_only = tmp_path / "c.json"
    old_scopes = "read:me read:account offline_access read:confluence:agent-interface search:confluence:agent-interface"
    confluence_only.write_text(json.dumps({"tokens": {"access_token": "x", "scope": old_scopes}}))
    assert asyncio.run(cc.search_tickets(["dedupe"], tmp_path / "missing.json")) == ([], cc.NO_JIRA)
    assert asyncio.run(cc.search_tickets(["dedupe"], confluence_only)) == ([], cc.OLD_SIGN_IN)  # signed in before Jira: told to sign in again
    assert "sign in again" in cc.OLD_SIGN_IN
    granted = set(cc.READ_ONLY_SCOPES.split())  # what the consent asks for: reads only, Jira included
    assert {"read:jira:agent-interface", "search:jira:agent-interface"} <= granted
    assert not any(w in s for s in granted for w in ("write", "manage", "delete"))


def test_live_searches_stay_on_the_settings_site_and_the_persons_allowed_spaces(monkeypatch, tmp_path):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from kb import confluence_connector as cc, web_map
    site, calls = "https://example.atlassian.net", []
    replies = {
        "getAccessibleAtlassianResources": {"data": {"resources": [{"cloudId": "other", "url": "https://elsewhere.atlassian.net"},
                                                                   {"cloudId": "c1", "url": site}]}},
        "searchConfluence": {"data": {"totalSize": 2, "results": [
            {"content": {"id": "1", "title": "Retry Policy", "_links": {"webui": "/p/1"}}, "resultGlobalContainer": {"title": "A", "displayUrl": "/spaces/ASP"}},
            {"content": {"id": "2", "title": "Retry Secrets", "_links": {"webui": "/p/2"}}, "resultGlobalContainer": {"title": "B", "displayUrl": "/spaces/BSP"}}]}},
        "getConfluenceContent": {"data": {"title": "Retry Policy", "body": "retry body"}},
        "searchJiraIssuesUsingJql": {"data": {"issues": [{"key": "AP-1", "fields": {"summary": "retry"}}, {"key": "BP-1", "fields": {"summary": "retry"}}]}}}

    @asynccontextmanager
    async def client(url, http_client=None):  # no network: the MCP session below answers
        yield None, None

    class Session:
        def __init__(self, *a):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def initialize(self):
            pass

        async def call_tool(self, name, args):
            calls.append((name, args))
            return SimpleNamespace(is_error=False, content=[SimpleNamespace(text=json.dumps(replies[name]))])
    monkeypatch.setattr(cc, "streamable_http_client", client)
    monkeypatch.setattr(cc, "ClientSession", Session)
    tok = tmp_path / "t.json"
    tok.write_text(json.dumps({"tokens": {"access_token": "x", "token_type": "Bearer"}}))

    def run(live, person=True):
        calls.clear()
        monkeypatch.setenv("KB_PERSON_ACCESS", "1") if person else monkeypatch.delenv("KB_PERSON_ACCESS", raising=False)

        def rule(store, pick=False):
            return ("none:",)
        if live is not None:
            rule.live = live
        marker = web_map.RULE.set(rule)
        try:
            return asyncio.run(cc.fetch_pages("retry policy", 3, tok)), asyncio.run(cc.search_tickets(["retry"], tok))
        finally:
            web_map.RULE.reset(marker)

    pages, (tickets, _) = run((site, frozenset({"ASP"}), frozenset({"AP"})))
    assert [p["id"] for p in pages["pages"]] == ["1"] and [t["key"] for t in tickets] == ["AP-1"]  # BSP / BP dropped
    cql = [a["cql"] for n, a in calls if n == "searchConfluence"]
    assert cql and all(q.startswith('space in ("ASP") AND ') for q in cql)
    assert all(a["cloudId"] == "c1" for n, a in calls if "cloudId" in a)  # the Settings page's site, never resources[0]
    assert [a["content_id"] for n, a in calls if n == "getConfluenceContent"] == ["1"]
    assert next(a["jql"] for n, a in calls if n == "searchJiraIssuesUsingJql").startswith('project in ("AP") AND (')
    for live, note in ((None, cc.NO_SCOPE), ((site, frozenset(), frozenset()), cc.NO_SCOPE)):  # no cap = no search at all
        pages, tickets = run(live)
        assert pages == {"pages": [], "note": note} and tickets == ([], note) and not calls
    pages, tickets = run(("https://nowhere.atlassian.net", frozenset({"ASP"}), frozenset({"AP"})))
    assert pages["note"] == cc.NO_SITE and tickets == ([], cc.NO_SITE)
    pages, (tickets, _) = run(None, person=False)  # local open mode: as before (first site, no cap)
    assert {p["id"] for p in pages["pages"]} == {"1", "2"} and len(tickets) == 2
    assert all(a["cloudId"] == "other" for n, a in calls if "cloudId" in a) and "space in" not in json.dumps(calls)


def test_a_flat_search_hit_reads_like_the_nested_one():
    """Atlassian's search now returns hits flat (seen live 2026-12-23); the rest of the code reads content.* and the container."""
    from kb import confluence_connector as cc
    flat = {"id": 7, "title": "Retry", "url": "/spaces/ORB/pages/7/Retry", "spaceKey": "ORB", "spaceName": "Orbit"}
    hit = cc._hit(flat)
    assert hit["content"] == {"id": "7", "title": "Retry", "space": {"key": "ORB"}, "_links": {"webui": "/spaces/ORB/pages/7/Retry"}}
    assert hit["resultGlobalContainer"]["title"] == "Orbit" and cc._space_key(hit) == "ORB"
    nested = {"content": {"id": "7", "title": "Retry"}}
    assert cc._hit(nested) is nested
