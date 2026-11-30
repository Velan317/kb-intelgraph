"""Application-level response cache — NOT the LLM provider's own prompt/
KV-cache (that lives entirely inside whichever LLM backend eventually
serves the agent's generation step, M8, not built yet since real LLM
access is still blocked; nothing to implement here for that side beyond
M7's context-assembly determinism, fixed alongside this in the same pass).

This caches the LLM's actual generated ANSWER for an exact repeat of
(query, retrieved context, model version), so a repeat question skips the
LLM call entirely. Exact-match only — a paraphrased near-duplicate query
is a cache miss here; semantic/fuzzy matching (embedding-similarity
lookup) is a real, separate enhancement, not built.

Invalidation rides on M9's existing dependency cascade (see
dependency_cascade.py's `cascade_and_invalidate_cache`) instead of
inventing its own staleness logic: when an artifact changes, every cached
response whose retrieved context depended on that artifact gets dropped.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any


def compute_cache_key(query: str, context: str, model_version: str) -> str:
    canonical = json.dumps(
        {
            "query": query.strip().lower(),
            "context_hash": hashlib.sha256(context.encode("utf-8")).hexdigest(),
            "model_version": model_version,
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_artifact_ids_from_results(results: list[tuple[str, float, dict[str, Any]]]) -> list[str]:
    """Extracts provenance directly from what M7 already returns (payload
    carries artifact_id, per embedding_storage.build_payload) — no extra
    plumbing needed to know which artifacts a cached response depends on."""
    return sorted({payload["artifact_id"] for _, _, payload in results if "artifact_id" in payload})


class LocalResponseCache:
    """In-memory — a cache is inherently rebuildable, unlike Bronze/audit's
    historical record, so no persistence-across-restarts requirement here."""

    def __init__(self):
        self._entries: dict[str, dict[str, Any]] = {}
        self._artifact_index: dict[str, set[str]] = {}  # artifact_id -> cache_keys depending on it

    def get(self, cache_key: str) -> dict[str, Any] | None:
        return self._entries.get(cache_key)

    def put(self, cache_key: str, query: str, response: str, source_artifact_ids: list[str], model_version: str) -> None:
        self._entries[cache_key] = {
            "query": query,
            "response": response,
            "source_artifact_ids": source_artifact_ids,
            "model_version": model_version,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }
        for artifact_id in source_artifact_ids:
            self._artifact_index.setdefault(artifact_id, set()).add(cache_key)

    def invalidate_by_artifact(self, artifact_id: str) -> int:
        cache_keys = self._artifact_index.pop(artifact_id, set())
        for cache_key in cache_keys:
            self._entries.pop(cache_key, None)
        return len(cache_keys)


def demo() -> None:
    cache = LocalResponseCache()
    query = "How does authentication work?"
    context = "The Authentication Service issues short-lived JWTs."
    key = compute_cache_key(query, context, model_version="model-v1")

    cache.put(key, query, "It uses short-lived JWTs.", ["confluence-5501"], "model-v1")
    assert cache.get(key)["response"] == "It uses short-lived JWTs."

    # a different context (content changed) -> different key, real cache miss
    different_key = compute_cache_key(query, "some other context entirely", model_version="model-v1")
    assert cache.get(different_key) is None

    assert cache.invalidate_by_artifact("confluence-5501") == 1
    assert cache.get(key) is None
    print("response_cache demo OK")


if __name__ == "__main__":
    demo()
