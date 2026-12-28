"""How the service reads pages for a request: the graph file handle and the fetch route (graph-first with live search,
or the file-backed demo stand-ins). Moved out of kb.service unchanged; kb.service re-exports these names."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("kb.service")


class GraphHandle:
    """intelgraph's graph file, reopened when the build job publishes a new one.

    One SQLite connection per thread: a connection shared by the event loop and the worker threads corrupted
    cursors under concurrent requests (InterfaceError, rows of one query read by another). A thread whose
    store is outdated drops it (closed when collected) and opens the new file; requests holding the old one finish on it."""

    def __init__(self, path: Path):
        self.path, self._local = path, threading.local()

    def get(self):
        from intelgraph.store import Store
        m = self.path.stat().st_mtime
        if getattr(self._local, "store", None) is None or m != self._local.mtime:
            self._local.store, self._local.mtime = Store(self.path), m
        return self._local.store


def _demo_pages(path: str):
    """File-backed stand-ins for Confluence (KB_DEMO_PAGES, the local sample demo only): page ids and a word-overlap search."""
    import re
    pages = [{"id": str(p["id"]), "title": p["title"], "url": "https://example.invalid/wiki" + p.get("_links", {}).get("webui", ""),
              "body": p["body"]["storage"]["value"]} for p in json.loads(Path(path).read_text())]
    words = lambda t: set(re.findall(r"[a-z0-9]{3,}", t.lower()))  # noqa: E731

    async def by_ids(ids: list[str], tok: Path) -> list[dict]:
        return [p for i in ids for p in pages if p["id"] == str(i)]

    async def search(q: str, n: int, tok: Path) -> dict:
        w = words(q)
        return {"pages": sorted(pages, key=lambda p: -len(w & words(p["title"] + " " + p["body"])))[:n]}
    return by_ids, search


def _demo_tickets(path: str | None):
    """File-backed stand-in for the live ticket text search (KB_DEMO_JIRA, a Jira export; the local sample demo only): every
    ticket is a candidate, as an OR-ed `text ~` search would return it, ranked the same way as live results. Unset: nothing."""
    from kb.intelgraph_fetch import ticket_seeds
    issues = [{"key": i["key"], "text": f"{i['fields'].get('summary') or ''}\n{i['fields'].get('description') or ''}"}
              for i in json.loads(Path(path).read_text())["issues"]] if path else []

    async def tickets(words: list[str], tok: Path) -> tuple[dict, str | None]:
        return ticket_seeds(issues, words), None
    return tickets


def _fetch(graph: Path, allow_for=lambda store, pick=False: None, store=None):
    """allow_for(store, pick=False): the asking person's rule, read per request (kb.web_map.RULE): every graph lookup, vector
    pick and live search below runs under it."""
    from kb import agentic, shared_read, web_map
    from kb.confluence_connector import fetch_by_ids, fetch_pages, search_tickets
    from kb import intelgraph_fetch
    from kb.intelgraph_fetch import graph_first, local_graph, local_grep, ticket_seeds

    async def search(q: str, n: int, tok: Path) -> dict:
        return await fetch_pages(q, max_pages=n, token_file=tok)

    async def tickets(words: list[str], tok: Path) -> tuple[dict, str | None]:  # live, under the person's own token file
        found, note = await search_tickets(words, tok)
        return ticket_seeds(found, words), note
    if os.environ.get("KB_DEMO_PAGES"):  # off unless set; the console shows a banner while it is on
        if os.environ.get("DATABRICKS_APP_NAME"):  # fixture pages would answer the signed agent API too
            raise RuntimeError("KB_DEMO_PAGES is for the local demo only: unset it in a deployed app")
        fetch_by_ids, search = _demo_pages(os.environ["KB_DEMO_PAGES"])
        tickets = _demo_tickets(os.environ.get("KB_DEMO_JIRA"))
    handle = GraphHandle(graph)
    # Pages by meaning, from the body vectors the graph build writes: always on, for the demo too. No vectors: [] and the
    # pick is graph + search as before. The search keeps its own slots in graph_first (SEARCH_SLOTS).
    nearest = {"nearest": intelgraph_fetch.local_nearest(handle, allow_for)}

    loc, code_source = local_graph(handle, allow_for)  # page ids under the person's pick list; code, commits and tickets under their rule
    # Live only, nothing stored: model-written searches (with KB_LLM), a ticket text search and a code search at question time.
    nearest |= {"rewrite": agentic.searches(), "code_search": local_grep(handle, allow_for)}

    async def confirm(ids: list[str]) -> set[str]:  # per person: only map titles the person's own token can open reach the loop's model
        check = getattr(web_map.RULE.get(), "confirm", None)
        return set(await check(ids)) if check else (set() if web_map.per_person() else set(ids))
    nearest["outline"] = intelgraph_fetch.local_outline(handle, allow_for, confirm)
    nearest["spaces"] = intelgraph_fetch.local_spaces(handle)
    first = graph_first(loc, fetch_by_ids, search, code_source, tickets=tickets, **nearest)

    async def fetch(q: str, n: int, tok: Path) -> dict:
        # Chosen per request: the refresher can publish the first graph long after the app started.
        if store is not None and shared_read.enabled() and not shared_read.personal_sign_in(tok):
            # KB_SHARED_READ (dev only): no personal sign-in, so the stored key reads. Any failure falls through
            # to today's path, which ends as sign-in required. Only the exception type is logged.
            try:
                if reader := await asyncio.to_thread(shared_read.Reader.from_store, store):
                    via = graph_first(loc, reader.by_ids, reader.search, code_source, **nearest) if graph.exists() else reader.search
                    return {**await via(q, n, tok), "shared_read": True}
            except Exception as exc:
                log.warning("shared read failed, asking for sign-in instead: %s", type(exc).__name__)
        return await (first if graph.exists() else search)(q, n, tok)
    return fetch
