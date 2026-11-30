"""Embed pages when they change, so answering a question only looks vectors up.

Profiling showed 97.6% of question time was embedding the passages of every fetched page.
Run this from whatever learns that pages changed - intelgraph's Confluence sync/webhook, or a
scheduled job - with KB_VECTOR_DB set, and the question path finds every passage already
embedded. A page missed here still works: it is embedded at question time, as before.

Uses the exact passage splitting of the question path (agent_kb_layer.passages), so the
vectors match the passages a question will look up. Also records which page each passage is on
(local_models.map_passages), so pages can be picked by meaning before any is fetched.
"""
from __future__ import annotations

from kb import local_models
from kb.agent_kb_layer import embedding_text, passages
from kb.embedding_storage import embed_many


def warm(pages: list[dict], batch: int = 50) -> int:
    """pages: {id, title, body}. Embeds (or finds already stored) every passage; returns the count."""
    n = 0
    for i in range(0, len(pages), batch):  # bounded batches: memory and SQLite's parameter limit
        by_page: dict[str, list[str]] = {str(p["id"]): [] for p in pages[i:i + batch]}  # a page left with no passage is unmapped too
        for a, c, _ in passages(pages[i:i + batch]):
            by_page[a.artifact_id.removeprefix("confluence-")].append(embedding_text(a, c))
        texts = [t for ts in by_page.values() for t in ts]
        embed_many(texts)
        local_models.map_passages(by_page)
        n += len(texts)
    return n
