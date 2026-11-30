"""intelgraph_fetch: graph pages first, search fills the rest, code appended, and the graph
being down or unset never changes what the search alone would return."""
import asyncio
from pathlib import Path

from kb import intelgraph_fetch
from kb.intelgraph_fetch import graph_first

TOK = Path("unused")


def page(i):
    return {"id": i, "title": f"T{i}", "url": None, "body": f"body {i}"}


async def search(q, n, tok):
    return {"pages": [page(i) for i in ("3", "1", "4", "5")][:n], "cql": "x"}


async def by_ids(ids, tok):
    return [page(i) for i in ids if i != "2"]  # page 2: this user can't open it


def test_graph_first_orders_dedupes_respects_permissions_and_appends_code():
    async def locate(q):
        return {"pages": [{"page_id": "1"}, {"page_id": "2"}], "code": [{"id": "fn:a", "repo": "r", "file": "a.py", "label": "a()"}]}

    async def source(item):
        return "def a(): ..."
    out = asyncio.run(graph_first(locate, by_ids, search, source)("q", 3, TOK))
    assert [p["id"] for p in out["pages"][:3]] == ["1", "3", "4"]  # graph first, 2 absent, search fills to 3, no dup of 1
    code = out["pages"][3]
    assert code["code"] is True and code["body"] == "def a(): ..." and code["id"].startswith("code-")
    assert out["cql"] == "x" and out["located"]["pages"][0]["page_id"] == "1"


def test_graph_failure_falls_back_to_search_alone():
    async def locate(q):
        raise ConnectionError("down")
    out = asyncio.run(graph_first(locate, by_ids, search)("q", 2, TOK))
    assert [p["id"] for p in out["pages"]] == ["3", "1"] and "ConnectionError" in out["located"]["error"]


def test_unreadable_code_is_left_out():
    async def locate(q):
        return {"pages": [], "code": [{"id": "fn:a", "repo": "r", "file": "a.py", "label": "a()"}]}

    async def source(item):
        return ""
    out = asyncio.run(graph_first(locate, by_ids, search, source)("q", 2, TOK))
    assert not any(p.get("code") for p in out["pages"])


def test_unset_url_returns_the_search_unchanged(monkeypatch):
    monkeypatch.delenv("INTELGRAPH_URL", raising=False)
    assert intelgraph_fetch.from_env(search, by_ids) is search


def test_graph_and_search_run_at_the_same_time():
    import time

    async def slow_locate(q):
        await asyncio.sleep(0.3)
        return {"pages": [{"page_id": "1"}], "code": []}

    async def slow_search(q, n, tok):
        await asyncio.sleep(0.3)
        return await search(q, n, tok)
    t = time.perf_counter()
    out = asyncio.run(graph_first(slow_locate, by_ids, slow_search)("q", 3, TOK))
    assert time.perf_counter() - t < 0.5  # the slower of the two, not their sum (0.6 s)
    assert [p["id"] for p in out["pages"]] == ["1", "3", "4"]


def test_merge_keeps_a_page_only_one_source_ranks_first():
    graph = [f"g{i}" for i in range(20)]
    vectors = ["v0"] + [f"x{i}" for i in range(8)] + graph  # v0: first by meaning, unknown to the graph
    assert "v0" in intelgraph_fetch.merge(graph, vectors)[:10]
    assert "v0" not in intelgraph_fetch.merge(graph, vectors, k=60)[:10]  # why k is 10: twenty shared pages outrank it
    assert intelgraph_fetch.merge(["a", "b"], ["b", "c"])[0] == "b" and intelgraph_fetch.merge(["a", "b"], []) == ["a", "b"]


def test_vector_pages_are_merged_with_the_graph_and_the_search_only_fills_gaps():
    searched = []

    async def locate(q):
        return {"pages": [{"page_id": "1"}, {"page_id": "9"}], "code": []}

    async def counted(q, n, tok):
        searched.append(q)
        return await search(q, n, tok)
    fetch = graph_first(locate, by_ids, counted, nearest=lambda q: ["7", "1", "8"])
    out = asyncio.run(fetch("q", 3, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "7", "9"] and not searched  # 1 is in both lists; every slot filled by id
    out = asyncio.run(graph_first(locate, by_ids, counted, nearest=lambda q: ["2", "1"])("q", 3, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "9", "3"] and searched == ["q"]  # page 2 can't be opened: the search fills its slot


def test_a_failing_vector_pick_leaves_graph_and_search_as_before():
    async def locate(q):
        return {"pages": [{"page_id": "1"}], "code": []}

    def broken(q):
        raise RuntimeError("model missing")
    out = asyncio.run(graph_first(locate, by_ids, search, nearest=broken)("q", 3, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "3", "4"]
