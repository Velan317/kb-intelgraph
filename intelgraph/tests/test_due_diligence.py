"""Due-diligence regressions: each test failed before its fix."""
from intelgraph.users import Users
from tests.test_central import central, h  # noqa: F401


def test_card_hides_what_the_caller_may_not_see(central):  # noqa: F811
    """A stored card is built for everyone; a jira-only caller must not read code paths from it."""
    c = central["client"]
    tok = Users(central["cfg"]["server"]["users"]).add("jo", ["jira:"], ["read"])
    card = c.get("/api/card", params={"id": "feature:PAY-7"}, headers=h(tok)).json()["card"]
    assert "payments/export.py" not in card and "export_invoices" not in card, card
    node = c.get("/api/node", params={"id": "feature:PAY-7"}, headers=h(tok)).json()
    assert "payments/export.py" not in node["card"]


def test_review_list_hides_links_to_invisible_nodes(central):  # noqa: F811
    c = central["client"]
    tok = Users(central["cfg"]["server"]["users"]).add("kim", ["jira:"], ["read"])
    node = c.get("/api/node", params={"id": "feature:PAY-7"}, headers=h(tok)).json()
    assert node["review"] == [] and node["rejected"] == [], node["review"]


def test_redirect_to_another_host_drops_credentials():
    import urllib.request

    from intelgraph.net import _SameHostRedirect
    req = urllib.request.Request("https://api.example.com/x", headers={"Authorization": "Bearer secret"})
    h = _SameHostRedirect()
    away = h.redirect_request(req, None, 302, "Found", {}, "https://evil.example.net/y")
    assert "Authorization" not in {k.title() for k in away.headers} | set(away.unredirected_hdrs)
    same = h.redirect_request(req, None, 302, "Found", {}, "https://api.example.com/z")
    assert same.get_header("Authorization") == "Bearer secret"


def test_chunked_and_malformed_bodies_are_capped(central):  # noqa: F811
    c, t = central["client"], central["tokens"]

    def chunks():
        for _ in range(3):
            yield b"x" * (600 << 10)       # no Content-Length: 1.8 MB in total
    assert c.post("/hooks/github", content=chunks()).status_code == 413
    r = c.post("/api/feedback", content=chunks(), headers={**h(t["admin"]), "Content-Type": "application/json"})
    assert r.status_code == 413
    bad = c.post("/hooks/github", content=b"{}", headers={"Content-Length": "abc"})
    assert bad.status_code in (400, 413)


def test_resync_drops_removed_parent_and_jira_refs(tmp_path):
    from intelgraph import confluence, jira
    from intelgraph.store import Store
    st = Store(tmp_path / "g.db")
    issue = lambda parent: {"key": "PAY-2", "fields": {"summary": "s", "parent": {"key": parent} if parent else None}}  # noqa: E731
    jira.load(st, [issue("PAY-1")])
    jira.load(st, [issue("PAY-9")])
    assert [e["dst"] for e in st.edges(src="jira:PAY-2", rel="child_of")] == ["jira:PAY-9"]
    jira.load(st, [issue(None)])
    assert st.edges(src="jira:PAY-2", rel="child_of") == []
    page = lambda body: {"id": "5", "title": "t", "spaceKey": "ENG", "body": {"storage": {"value": body}}}  # noqa: E731
    confluence.load(st, [page("see /browse/PAY-1")])
    confluence.load(st, [page("nothing")])
    assert st.edges(src="conf:5", rel="specifies") == []
