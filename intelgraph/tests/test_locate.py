"""locate(): the retrieval front stage. Ranked pages/code with reasons, stemming, access lists,
the residency mode that keeps no page body, and the one-time index migration."""
import sqlite3

from intelgraph import confluence, query
from intelgraph.api import App
from intelgraph.locate import locate
from intelgraph.store import Store

PAGES = [
    {"id": "10", "title": "Payment retries", "spaceKey": "PAY",
     "body": {"storage": {"value": "<p>Retries back off exponentially, capped at 30 seconds. See <code>retry_payment()</code>.</p>"}}},
    {"id": "11", "title": "Team lunch", "spaceKey": "HR", "body": {"storage": {"value": "<p>Pizza on Fridays.</p>"}}},
    {"id": "12", "title": "Ledger design", "spaceKey": "FIN",
     "body": {"storage": {"value": "<p>The ledger retries failed postings nightly.</p>"}}},
]


def graph(tmp_path, index_body=True):
    s = Store(tmp_path / "g.db", content=True)
    s.add_node("code:pay:retry_payment", "function", "retry_payment()", repo="pay", source_file="pay/retry.py", line=4)
    s.add_node("code:pay:unrelated", "function", "render_invoice()", repo="pay", source_file="pay/invoice.py", line=1)
    confluence.load(s, PAGES, "https://acme.atlassian.net", index_body=index_body)
    s.add_edge("conf:10", "code:pay:retry_payment", "names_code", evidence="page names retry_payment()")
    s.commit()
    return s


def test_ranks_pages_and_reaches_code_through_links(tmp_path):
    s = graph(tmp_path)
    r = locate(s, "How do payment retries back off?")
    assert r["pages"][0]["page_id"] == "10"  # title + body, stemmed: "retry" finds "Retries"
    assert "11" not in [p["page_id"] for p in r["pages"]]
    assert r["code"][0]["file"] == "pay/retry.py"
    assert any("names_code" in w for w in r["code"][0]["why"])  # the reason travels with the result
    assert "render_invoice()" not in [c["label"] for c in r["code"]]
    assert locate(s, "how does the")["pages"] == []  # filler only: nothing to look for


def test_access_list_filters_every_result(tmp_path):
    s = graph(tmp_path)
    token = query.ALLOW.set(("confluence:FIN",))
    try:
        ids = [p["page_id"] for p in locate(s, "retries")["pages"]]
    finally:
        query.ALLOW.reset(token)
    assert ids == ["12"]


def test_residency_mode_keeps_titles_and_links_but_no_body(tmp_path):
    s = graph(tmp_path, index_body=False)
    assert s.node("conf:10")["text"] == "Payment retries\nPAY"  # title + space (its key: the fixture has no space name)
    assert not s.search("exponentially")  # body words are not stored or searchable
    assert locate(s, "payment retries")["pages"][0]["page_id"] == "10"
    assert locate(s, "payment retries")["code"][0]["file"] == "pay/retry.py"  # links were read before the body was dropped


def test_old_index_is_rebuilt_with_stemming(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',"
                      " acl TEXT NOT NULL DEFAULT '', attrs TEXT NOT NULL DEFAULT '{}');"
                      "CREATE VIRTUAL TABLE nodes_fts USING fts5 (id UNINDEXED, label, text);"
                      "INSERT INTO nodes VALUES ('conf:1','page','Retries','','','{}');"
                      "INSERT INTO nodes_fts VALUES ('conf:1','Retries','');")
    con.close()
    s = Store(db)
    assert [r["id"] for r in s.search("retry")] == ["conf:1"]


def test_api_route(tmp_path):
    app = App(tmp_path / "g.db", store=graph(tmp_path))
    out = app.call("GET", "/api/locate", {"q": "payment retry", "pages": "1"}, None)
    assert [p["page_id"] for p in out["pages"]] == ["10"]  # pages=1 is honoured
    assert out["code"][0]["file"] == "pay/retry.py"


def test_replacing_a_node_leaves_one_search_entry_and_a_fresh_load_scans_nothing(tmp_path):
    s = Store(tmp_path / "g.db", content=True)
    s.add_node("conf:1", "page", "Retry policy", text="alpha backoff")
    s.add_node("conf:1", "page", "Retry policy", text="beta backoff")  # replace: old text must leave the index
    assert [h["id"] for h in s.search("beta")] == ["conf:1"] and s.search("alpha") == []
    assert s.db.execute("SELECT count(*) FROM nodes_fts WHERE id='conf:1'").fetchone()[0] == 1
    s.add_node("conf:1", "page", "stub", stub=True)  # a stub never overwrites a real node
    assert s.node("conf:1")["label"] == "Retry policy"
    s.close()


def test_graph_built_before_rowid_alignment_is_migrated_once(tmp_path):
    s = Store(tmp_path / "g.db", content=True)
    s.add_node("conf:1", "page", "Retry policy", text="alpha")
    s.db.executescript("DELETE FROM meta WHERE key='fts_rowid'; DELETE FROM nodes_fts; "
                       "INSERT INTO nodes_fts (rowid, id, label, text) VALUES (999, 'conf:1', 'Retry policy', 'alpha');")
    s.close()  # an older graph: index rowids unrelated to node rowids
    s = Store(tmp_path / "g.db", content=True)
    s.add_node("conf:1", "page", "Retry policy", text="beta")
    assert [h["id"] for h in s.search("beta")] == ["conf:1"] and s.search("alpha") == []
    s.close()
