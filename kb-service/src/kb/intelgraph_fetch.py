"""Graph-first page selection: intelgraph says which pages and code to read first.

    question -> intelgraph locate (pages, code; ranked, with reasons)
             -> with stored passage vectors (kb.precompute's; the graph build's via local_nearest, not wired yet): the pages
                closest in meaning to the question, merged with the graph's by rank
             -> those pages fetched LIVE under the user's own grant (Confluence decides access)
             -> the keyword search fills the remaining slots (an empty graph never does worse
                than the search alone); with vectors it runs only if slots are left
             -> located code read through intelgraph and added as citable passages

Why the vectors: the graph and the search both match words. On questions that paraphrase the page
(held-out set 4) the right page was in the graph's top 3 for 17/40 and in the search's 10 for 6/40,
so it was never fetched for 22/40; merged with the vector pick it is in the 10 fetched for 34/40.

intelgraph stores no page text (map only; always on Databricks, see intelgraph/store.py): it
only needs titles and links to pick candidates. Everything returned here then goes through
the layer's usual scan, rerank, evidence gate and answer guard; nothing is trusted because
the graph picked it.

Switched on by INTELGRAPH_URL (+ INTELGRAPH_TOKEN, a read-only intelgraph token for the
agent). Unset: the layer uses the keyword search exactly as before.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from kb import local_models

log = logging.getLogger(__name__)

Locate = Callable[[str], Awaitable[dict]]
FetchByIds = Callable[[list[str], Path], Awaitable[list[dict]]]
Search = Callable[[str, int, Path], Awaitable[dict]]
CodeSource = Callable[[dict], Awaitable[str]]
Rewrite = Callable[[str], Awaitable[list[str]]]
LiveSearch = Callable[[list[str], Path], Awaitable[tuple[dict, str | None]]]  # (words, the person's token file) -> (seeds, note)
WORDS = 24  # request + model-search words handed to the live ticket and code searches
# Graph candidates first, the search fills the rest. Top 3 already held every answer page on the
# held-out set (40/40); more graph pages only pushed out search pages the lab set needed.
GRAPH_PAGES = int(os.environ.get("KB_GRAPH_PAGES", "3"))
CODE = 3
CHANGES = 3  # commits / pull requests added as passages; like the code they come after the pages, never in place of them
ISSUES = 2   # ticket titles added as passages
SEARCH_SLOTS = 3  # page slots the keyword search keeps when the vectors pick too. ponytail: set on the fictional sample; re-check on a real corpus
LOCATE_PAGES = 30  # graph candidates asked for when they are merged with the vector pick (10 lost 2 answer pages of 40)
Nearest = Callable[[str], list[str]]
# Code, commits and tickets scoring under this are not shown and not read as passages when the request names no subject
# (with a subject, the on-subject check decides). locate() scores 0-1 per signal, text matches normalised to the best
# hit: a ticket matching one common word of a retry question scored 0.36 and the commit that merely names that ticket
# 0.15; real matches score 0.7 and up, and a ticket one hop from a strong commit 0.4. ponytail: tuned on the fictional fixtures.
FLOOR = 0.4


def merge(*ranked: list[str], k: int = 10) -> list[str]:
    """Reciprocal rank fusion: a page scores 1/(k + rank) in every list that has it. k = 10, not the
    usual 60: at 60 a page two sources both rank 30th beats one a single source ranks first (at 10 both
    must rank it about 10th), and the page the vectors ranked first, unknown to the graph, fell out of
    the 10 fetched."""
    score: dict[str, float] = {}
    for pages in ranked:
        for rank, page in enumerate(pages, 1):
            score[page] = score.get(page, 0.0) + 1 / (k + rank)
    return sorted(score, key=score.get, reverse=True)  # stable: ties keep the first list's order


def _fuse(first: list[dict], extra: list[list[dict]]) -> list[dict]:
    """The search's pages for the request, fused by rank with the pages of the model-written searches. A page only those
    found is marked live: it is never kept in a cache beyond this request."""
    by_id = {p["id"]: p for p in first}
    for pages in extra:
        for p in pages:
            by_id.setdefault(p["id"], p | {"live": True})
    return [by_id[i] for i in merge([p["id"] for p in first], *[[p["id"] for p in ps] for ps in extra])]


def ticket_seeds(issues: list[dict], words: list[str]) -> dict:
    """Tickets a live text search returned ([{"key", "text"}], text = summary + description, read under the person's token
    and dropped after this call) -> locate seeds. Words match as whole words, a plural as its singular (as Jira's text search does)."""
    from intelgraph.query import weigh
    stem = lambda w: w[:-1] if len(w) > 3 and w.endswith("s") else w  # noqa: E731
    want = {stem(w): w for w in words}
    hits = {}
    for i in issues:
        got = {want[s] for s in map(stem, re.findall(r"[a-z0-9_]+", i["text"].lower())) if s in want}
        if got:
            hits[f"jira:{i['key']}"] = got
    return weigh(hits, "live ticket search")


def graph_first(locate: Locate, fetch_by_ids: FetchByIds, search: Search, code_source: CodeSource | None = None,
                graph_pages: int = GRAPH_PAGES, code: int = CODE, nearest: Nearest = local_models.nearest_pages,
                rewrite: Rewrite | None = None, tickets: LiveSearch | None = None, code_search: LiveSearch | None = None):
    """rewrite: request -> a few model-written keyword searches ([] without a model). tickets, code_search: (words, the
    person's token file) -> (locate seeds, note or None), run live. All three None: exactly the fetch before them."""
    async def near(question: str) -> list[str]:
        try:
            return [str(i) for i in await asyncio.to_thread(nearest, question)]
        except Exception as exc:  # no vector store, or its model failed to load: graph + search as before
            log.warning("vector page pick failed, using the graph and the search: %s", exc)
            return []

    async def find(question: str, seeds: dict) -> dict:
        try:
            return await (locate(question, live=seeds) if seeds else locate(question))
        except Exception as exc:  # graph down or misconfigured: answer from the search alone
            log.warning("intelgraph locate failed, using the search alone: %s", exc)
            return {"pages": [], "code": [], "error": f"{type(exc).__name__}: {exc}"[:200]}

    async def live(name: str, run: LiveSearch | None, words: list[str], token_file: Path) -> tuple[dict, str | None]:
        if run is None:
            return {}, None
        try:
            return await run(words, token_file)
        except Exception as exc:  # a live search that fails adds nothing; the response says so
            log.warning("live %s search failed: %s", name, type(exc).__name__)
            return {}, f"{name} search failed ({type(exc).__name__})"

    async def fetch(question: str, max_pages: int, token_file: Path) -> dict:
        queries = await rewrite(question) if rewrite else []
        words = []
        if tickets or code_search:
            from intelgraph.locate import terms
            words = list(dict.fromkeys(w for q in [question, *queries] for w in terms(q)))[:WORDS]
        by_vector = await near(question)

        async def located() -> tuple[dict, dict, str | None, str | None]:  # the live searches, then the lookup they seed
            (issue_seeds, issue_note), (code_seeds, code_note) = await asyncio.gather(
                live("ticket", tickets, words, token_file), live("code", code_search, words, token_file))
            seeds = {**code_seeds, **issue_seeds}
            return await find(question, seeds), seeds, issue_note, code_note
        (found, seeds, issue_note, code_note), rest, *extra = await asyncio.gather(
            located(), search(question, max_pages, token_file), *(search(q, SEARCH_SLOTS, token_file) for q in queries))
        if extra:
            rest = {**rest, "pages": _fuse(rest["pages"], [e["pages"] for e in extra])}
        ids = [str(p["page_id"]) for p in found["pages"]]
        # With vectors the graph + vector ids would fill every slot and loosely related pages crowded out the one the words
        # find (held-out H10), so the search always keeps SEARCH_SLOTS. Fusing all three lists instead was measured too:
        # one more wrong-product source with the hosted re-ranker.
        ids = merge(ids, by_vector)[:max(1, max_pages - SEARCH_SLOTS)] if by_vector else ids[:min(graph_pages, max_pages)]
        pages = await fetch_by_ids(ids, token_file) if ids else []  # pages this user can't open are absent
        stale = {str(p["page_id"]) for p in found["pages"] if p.get("stale")}  # code changed after the page was edited
        pages = [p | {"graph_stale": True} if p["id"] in stale else p for p in pages]
        seen = {p["id"] for p in pages}
        pages += [p for p in rest["pages"] if p["id"] not in seen][:max_pages - len(pages)]
        found = {**found, **{k: [i for i in found.get(k, []) if i.get("score", 1) >= FLOOR] for k in ("code", "changes", "issues")}}
        for c in found["code"][:code] if code_source else []:
            text = await code_source(c)
            if text.strip():
                pages.append({"id": "code-" + hashlib.sha256(c["id"].encode()).hexdigest()[:12],
                              "title": f"{c['repo']}/{c['file']} {c['label']}", "url": None, "body": text, "code": True})
        for c in found["changes"][:CHANGES]:
            pages.append(_change_page(c))
        for i in found["issues"][:ISSUES]:
            pages.append({"id": "issue-" + hashlib.sha256(i["id"].encode()).hexdigest()[:12], "title": f"{i['key']} {i['label']}", "url": None,
                          "body": "\n".join([f"Ticket {i['key']}: {i['label']}"] + [f"{k}: {i[k]}" for k in ("type", "status") if i.get(k)]),
                          "graph": "issue"})
        notes = {k: v for k, v in (("tickets", issue_note), ("code", code_note), ("pages", rest.get("note"))) if v}
        if tickets is None:
            notes["tickets"] = "not searched: no live ticket search under the person's own sign-in on this path"
        return {**rest, "pages": pages, "located": found,
                "live": {"seeds": seeds, "notes": notes, **({"queries": queries} if queries else {})}}
    return fetch


def _change_page(c: dict) -> dict:
    """One short citable passage for a commit or pull request: what it is, when, by whom, which tickets, which files."""
    lines = [f"{c['kind']} in {c['repo']}: {c['label']}"] + [f"{k}: {v}" for k, v in (
        ("date", c.get("date")), ("author", c.get("author")), ("state", c.get("state")),
        ("tickets", ", ".join(c.get("tickets", []))), ("files", ", ".join(c.get("files", [])))) if v]
    return {"id": "change-" + hashlib.sha256(c["id"].encode()).hexdigest()[:12], "title": f"{c['kind']} {c['label']}", "url": None,
            "body": "\n".join(lines), "graph": "change"}


async def _get(base: str, token: str, path: str, **params) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(f"{base.rstrip('/')}{path}", params=params, headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        return r.json()


def http_locate(base: str, token: str) -> Locate:
    async def locate(question: str) -> dict:
        return await _get(base, token, "/api/locate", q=question, pages=LOCATE_PAGES)
    return locate


def http_source(base: str, token: str, lines: int = 60) -> CodeSource:
    async def source(item: dict) -> str:
        try:
            return (await _get(base, token, "/api/source", id=item["id"], lines=lines))["source"]
        except (httpx.HTTPError, KeyError) as exc:  # code that can't be read is left out, never guessed
            log.warning("intelgraph source %s unreadable: %s", item["id"], exc)
            return ""
    return source


def local_graph(handle, allow_for, lines: int = 60) -> tuple[Locate, CodeSource]:
    """locate and code source for a graph file on this machine, under the asking person's rule (allow_for(store, pick):
    None = everything). Pages are only ids to fetch live (the fetch is the permission check), picked under the pick list;
    code, commits and tickets, which are shown to people, under the rule itself."""
    from intelgraph import query
    from intelgraph.locate import locate as find

    async def loc(question: str, live: dict | None = None) -> dict:
        def look() -> dict:  # in a worker thread, with that thread's own connection (the lookup embeds the request)
            store = handle.get()
            allow, pick = allow_for(store), allow_for(store, pick=True)
            token = query.ALLOW.set(pick)
            try:
                found = find(store, question, pages=LOCATE_PAGES, live=live)
                if pick != allow:
                    query.ALLOW.set(allow)
                    found |= {k: v for k, v in find(store, question, pages=LOCATE_PAGES, live=live).items() if k in ("issues", "changes", "code")}
                return found
            finally:
                query.ALLOW.reset(token)
        return await asyncio.to_thread(look)

    async def source(item: dict) -> str:
        def read() -> str:  # the store is fetched here: a connection belongs to the thread that uses it
            store = handle.get()
            allow = allow_for(store)
            if allow is not None and ((store.node(f"repo:{item.get('repo')}") or {}).get("attrs") or {}).get("remote"):
                return ""  # an API-mapped repo's lines would be read with the service's code-host token: never for a person
            token = query.ALLOW.set(allow)
            try:
                return query.source(store, item["id"], lines)
            except ImportError:  # a repo read through the API: its lines are not fetched from inside this app
                return ""
            finally:
                query.ALLOW.reset(token)
        return await asyncio.to_thread(read)
    return loc, source


def local_grep(handle, allow_for):
    """Live code search over the local checkouts the map points at (query.grep), under the map's visibility rule. The token
    file is taken for the code host variant to come: a local checkout is read with the service's own file access."""
    from intelgraph import query

    async def code_search(words: list[str], token_file: Path) -> tuple[dict, str | None]:
        def run():
            store = handle.get()
            token = query.ALLOW.set(allow_for(store))
            try:
                return query.grep(store, words)
            finally:
                query.ALLOW.reset(token)
        return await asyncio.to_thread(run)
    return code_search


def local_nearest(handle, allow_for=lambda store, pick=False: None, n: int = LOCATE_PAGES) -> Nearest:
    """The pages closest in meaning to the request: from the graph's own title and body-passage vectors (written by the graph
    build, so a deployed app has them without kb.precompute), merged by rank with kb.precompute's vector file when that has
    any. Neither: [], and the pick is the graph + search as before. Called in a worker thread (handle.get() is per thread).
    Only pages of the asking person's pick list (allow_for(store, pick=True); None = all): no other space's id is fetched or logged."""
    from intelgraph import query
    from intelgraph.locate import near_pages

    def nearest(question: str) -> list[str]:
        store = handle.get()
        allow = allow_for(store, pick=True)
        token = query.ALLOW.set(allow)
        try:
            ids = merge(near_pages(store, question, n), local_models.nearest_pages(question, n))
            return [i for i in ids if allow is None or query.allowed(store.node(f"conf:{i}"))][:n]
        finally:
            query.ALLOW.reset(token)
    return nearest


def from_env(search: Search, fetch_by_ids: FetchByIds):
    """The layer's fetch: graph-first when INTELGRAPH_URL is set, else the search unchanged."""
    base = os.environ.get("INTELGRAPH_URL")
    if not base:
        return search
    token = os.environ.get("INTELGRAPH_TOKEN", "")
    return graph_first(http_locate(base, token), fetch_by_ids, search, http_source(base, token))
