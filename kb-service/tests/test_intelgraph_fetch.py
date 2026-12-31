"""intelgraph_fetch: graph pages first, search fills the rest, code appended, and the graph
being down or unset never changes what the search alone would return."""
import asyncio
from pathlib import Path

import pytest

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


def test_vector_pages_are_merged_with_the_graph_and_the_search_keeps_its_slots():
    async def locate(q):
        return {"pages": [{"page_id": "1"}, {"page_id": "9"}], "code": []}
    out = asyncio.run(graph_first(locate, by_ids, search, nearest=lambda q: ["7", "1", "8"])("q", 6, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "7", "9", "3", "4", "5"]  # 1 is in both lists; the last three slots stay the search's
    out = asyncio.run(graph_first(locate, by_ids, search, nearest=lambda q: ["2", "1"])("q", 6, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "9", "3", "4", "5"]  # page 2 can't be opened: the search fills that slot too


def test_a_failing_vector_pick_leaves_graph_and_search_as_before():
    async def locate(q):
        return {"pages": [{"page_id": "1"}], "code": []}

    def broken(q):
        raise RuntimeError("model missing")
    out = asyncio.run(graph_first(locate, by_ids, search, nearest=broken)("q", 3, TOK))
    assert [p["id"] for p in out["pages"]] == ["1", "3", "4"]


def test_wide_reads_run_in_a_bounded_pool_in_order_and_are_counted(monkeypatch):
    from kb import trace
    monkeypatch.setattr(intelgraph_fetch, "READ_POOL", 4)
    batches, running, peak = [], [0], [0]

    async def slow_ids(ids, tok):
        batches.append(list(ids))
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.01)
        running[0] -= 1
        return [page(i) for i in ids if i != "2"]

    async def run():
        t = trace.start("t")
        out, failed = await intelgraph_fetch.read_pages(slow_ids, [str(i) for i in range(10)], TOK)
        assert failed == 0
        return out, t
    out, t = asyncio.run(run())
    assert [p["id"] for p in out] == [str(i) for i in range(10) if i != 2] and len(batches) == 4 and peak[0] == 4
    assert t["counts"] == {"live_calls": 4, "pages_read": 9} and [s["stage"] for s in t["stages"]] == ["live_read"]


def test_the_matched_section_is_passed_through_with_its_page():
    async def locate(q):
        return {"pages": [{"page_id": "1", "section": {"text": "Passwords", "anchor": "passwords"}}, {"page_id": "3"}], "code": []}
    out = asyncio.run(graph_first(locate, by_ids, search)("q", 3, TOK))
    assert out["pages"][0]["section"] == {"text": "Passwords", "anchor": "passwords"} and "section" not in out["pages"][1]


def test_one_failed_batch_keeps_the_other_pages_and_a_sign_in_failure_stops_the_rest(monkeypatch):
    from kb import trace
    monkeypatch.setattr(intelgraph_fetch, "READ_POOL", 4)

    class SignInRequired(RuntimeError):
        pass

    def reader(error):
        async def by_ids_(ids, tok):
            if "1" in ids:
                raise error
            await asyncio.sleep(0.05)
            return [page(i) for i in ids]
        return by_ids_

    async def run():
        t = trace.start("t")
        pages, failed = await intelgraph_fetch.read_pages(reader(RuntimeError("429")), [str(i) for i in range(1, 9)], TOK)
        return pages, failed, t
    pages, failed, t = asyncio.run(run())
    assert [p["id"] for p in pages] == ["3", "4", "5", "6", "7", "8"] and failed == 1 and t["counts"]["live_failures"] == 1

    async def locate(q):
        return {"pages": [{"page_id": "1"}, {"page_id": "3"}], "code": []}
    out = asyncio.run(graph_first(locate, reader(RuntimeError("429")), search)("q", 3, TOK))
    assert [p["id"] for p in out["pages"]][:1] == ["3"] and out["live"]["notes"]["read"].startswith("partial")
    with pytest.raises(SignInRequired):
        asyncio.run(intelgraph_fetch.read_pages(reader(SignInRequired()), [str(i) for i in range(1, 9)], TOK))
