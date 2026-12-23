"""Pages by meaning from the graph's own vectors: the build embeds page bodies, the app feeds the nearest pages into
graph_first's existing merge, and /api/health says whether that is really on. A fake embedder stands in for the model."""
import asyncio
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
from intelgraph import embed  # noqa: E402
from intelgraph.store import Store  # noqa: E402

from kb import intelgraph_fetch, local_models  # noqa: E402
from kb.intelgraph_fetch import graph_first, local_nearest  # noqa: E402
from kb.service import GraphHandle, _meaning  # noqa: E402

CONCEPTS = [{"redelivery", "retry", "retries", "resend"}, {"invoice", "billing"}, {"upload", "attachment"}]
TOK = Path("unused")


def fake(texts, query=False):
    return [[float(sum(w in c for w in re.findall(r"[a-z]+", t.lower()))) + 0.01 * j for j, c in enumerate(CONCEPTS)] for t in texts]


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "meaning_embedder", lambda download=False: fake)
    monkeypatch.setattr(local_models, "nearest_pages", lambda q, n=30: [])  # no kb.precompute vector file
    s = Store(tmp_path / "graph.db", content=True)  # bodies kept: a local opt-in
    s.add_node("conf:7", "page", "Delivery notes", text="Delivery notes\nA failed message is resent with redelivery.", acl="confluence:ORB", page_id="7")
    s.add_node("conf:8", "page", "Billing notes", text="Billing notes\nInvoice totals.", acl="confluence:ORB", page_id="8")
    s.commit()
    return s


def test_a_page_found_only_by_a_synonym_in_its_body_reaches_the_fetch(graph):
    embed.build_vectors(graph, fake)
    graph.commit()
    nearest = local_nearest(GraphHandle(graph.path))
    assert nearest("how many retries before giving up")[0] == "7"  # no word in common with page 7

    async def locate(q):  # the graph's words find only the billing page
        return {"pages": [{"page_id": "8"}], "code": []}

    async def by_ids(ids, tok):
        return [{"id": i, "title": i, "url": None, "body": i} for i in ids]

    async def search(q, n, tok):
        return {"pages": []}
    out = asyncio.run(graph_first(locate, by_ids, search, nearest=nearest)("how many retries before giving up", 10, TOK))
    assert "7" in [p["id"] for p in out["pages"]]


def test_no_body_at_rest_no_body_vectors_and_health_says_so(graph, tmp_path):
    t = Store(tmp_path / "t.db")  # map only (the default): the body given here is dropped
    t.add_node("conf:7", "page", "Delivery notes", text="Delivery notes\nA failed message is resent.", acl="confluence:ORB", page_id="7")
    t.commit()
    embed.build_vectors(t, fake)
    t.commit()
    assert set(t.vector_hashes()) == {"conf:7"} and t.node("conf:7")["text"] == "Delivery notes"
    h = _meaning(t.path)  # title vectors alone are search by meaning; no content is stored
    assert h == {"graph_meaning": True, "graph_vectors": 1, "graph_stores_content": False}


def test_health_is_on_only_with_body_vectors_of_this_model_and_a_loadable_model(graph, monkeypatch, tmp_path):
    assert _meaning(tmp_path / "none.db") == {"graph_meaning": False, "graph_vectors": 0, "graph_meaning_problem": "no graph",
                                              "graph_stores_content": False}
    embed.build_vectors(graph, fake)
    graph.commit()
    assert _meaning(graph.path) == {"graph_meaning": True, "graph_vectors": 4, "graph_stores_content": True}  # two titles, two body passages
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb-service")  # a deployed app with such a graph says so, loudly
    assert "only the map may be stored" in _meaning(graph.path)["graph_content_problem"]
    monkeypatch.delenv("DATABRICKS_APP_NAME")
    monkeypatch.setattr(embed, "meaning_embedder", lambda download=False: None)
    assert "not loadable" in _meaning(graph.path)["graph_meaning_problem"]
    monkeypatch.setattr(embed, "MODEL", "other/model")
    assert "this app runs 'other/model'" in _meaning(graph.path)["graph_meaning_problem"]


def test_a_changed_body_is_embedded_again_and_nothing_else(graph):
    embed.build_vectors(graph, fake)
    graph.commit()
    graph.add_node("conf:8", "page", "Billing notes", text="Billing notes\nInvoice totals and upload of receipts.", acl="confluence:ORB", page_id="8")
    assert embed.build_vectors(graph, fake)["embedded"] == 1


def test_without_graph_vectors_the_pick_is_as_before(graph):
    assert local_nearest(GraphHandle(graph.path))("retries") == []
    assert intelgraph_fetch.merge([], []) == []
