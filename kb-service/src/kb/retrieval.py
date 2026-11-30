"""M7 — Retrieval Orchestration: Query Time.

Query-type-adaptive weighting between BM25 and vector search, per the
engagement's own earlier decision (KB-design chat thread): identifier
lookups favor BM25 (~90/10), conceptual questions favor vector (~90/10),
mixed queries split evenly — rather than always running a fixed 50/50
hybrid regardless of what's actually being asked.

# ponytail: re-ranking is a cross-signal-agreement boost (a chunk both
# BM25 and vector agree on gets bumped), not a real cross-encoder model —
# none installed or confirmed available. Same honesty note as M6's embed().
# A real cross-encoder re-ranking pass now exists as a separate step
# (kb.reranking) applied to this function's shortlist — kept out of here so
# retrieve() stays model-free and the gateway contract is unchanged.
"""
from __future__ import annotations

import re
from enum import Enum

from kb.embedding_storage import LocalVectorStore, build_payload, embed, embed_query
from kb.organization import BM25Index

_IDENTIFIER_PATTERNS = [
    re.compile(r"\b\w*[a-z][A-Z]\w*\b"),  # camel/Pascal hump: authenticateUser, JWTAuthenticationFilter
    re.compile(r"\b\w+\.\w{2,4}\b"),  # dotted reference: InvoiceRepository.java
    re.compile(r"\b[A-Z]{2,}-?\d+\b"),  # error code: ORA-12514, HTTP403
    re.compile(r"\b[A-Z][a-zA-Z]*Exception\b"),  # exception class name
]


class QueryType(str, Enum):
    IDENTIFIER_LOOKUP = "identifier_lookup"
    CONCEPTUAL = "conceptual"
    MIXED = "mixed"


_WEIGHTS = {
    QueryType.IDENTIFIER_LOOKUP: (0.1, 0.9),  # (vector_weight, bm25_weight)
    QueryType.CONCEPTUAL: (0.9, 0.1),
    QueryType.MIXED: (0.5, 0.5),
}


def classify_query(query: str) -> QueryType:
    match_count = sum(1 for p in _IDENTIFIER_PATTERNS if p.search(query))
    word_count = len(query.split())
    if match_count == 0:
        return QueryType.CONCEPTUAL
    if word_count <= 4:
        return QueryType.IDENTIFIER_LOOKUP
    return QueryType.MIXED


def _normalize(scores: dict[str, float]) -> dict[str, float]:
    if not scores:
        return {}
    values = list(scores.values())
    lo, hi = min(values), max(values)
    if hi == lo:
        return {k: 1.0 for k in scores}
    return {k: (v - lo) / (hi - lo) for k, v in scores.items()}


def retrieve(
    query: str,
    vector_store: LocalVectorStore,
    bm25_index: BM25Index | None,
    top_k: int = 5,
    metadata_filter=None,
) -> list[tuple[str, float, dict]]:
    query_type = classify_query(query)
    vector_weight, bm25_weight = _WEIGHTS[query_type]

    vector_raw = vector_store.search(embed_query(query), top_k=top_k * 3, metadata_filter=metadata_filter)
    bm25_raw = bm25_index.search(query, top_k=top_k * 3) if bm25_index is not None else []

    vector_scores = _normalize({cid: score for cid, score, _ in vector_raw})
    bm25_scores = _normalize(dict(bm25_raw))
    payload_by_id = {cid: payload for cid, _, payload in vector_raw}

    combined = []
    for chunk_id in set(vector_scores) | set(bm25_scores):
        score = vector_weight * vector_scores.get(chunk_id, 0.0) + bm25_weight * bm25_scores.get(chunk_id, 0.0)
        if chunk_id in vector_scores and chunk_id in bm25_scores:
            score += 0.1  # cross-signal agreement boost, the re-ranking step
        combined.append((chunk_id, score, payload_by_id.get(chunk_id, {})))

    # sort key includes chunk_id, not just score: `set(...)` above has
    # hash-dependent iteration order (randomized per process), so without
    # a deterministic tiebreaker, equal-score ties would land in different
    # positions across runs/calls -- silently killing prompt-cache hit rate
    # downstream, since caching keys on an exact prefix match.
    combined.sort(key=lambda r: (-r[1], r[0]))
    return combined[:top_k]


def assemble_context(results: list[tuple[str, float, dict]], chunk_text_by_id: dict[str, str]) -> str:
    return "\n\n---\n\n".join(chunk_text_by_id[cid] for cid, _, _ in results if cid in chunk_text_by_id)


def retrieve_gated(
    capability,  # kb.zerotrust.capability.RetrievalCapability, untyped here to avoid a retrieval->zerotrust dependency
    query: str,
    vector_store: LocalVectorStore,
    bm25_index: BM25Index | None,
    top_k: int = 5,
    metadata_filter=None,
) -> list[tuple[str, float, dict]]:
    """The intended agent-facing entry point: requires a capability minted
    by KBGateway after real authorization, not just a bare call to
    retrieve(). See kb/zerotrust/capability.py for what this does and
    doesn't actually enforce."""
    from kb.zerotrust.capability import RetrievalCapability

    if not isinstance(capability, RetrievalCapability):
        raise PermissionError("retrieve_gated() requires a RetrievalCapability minted by KBGateway")
    return retrieve(query, vector_store, bm25_index, top_k=top_k, metadata_filter=metadata_filter)


def demo() -> None:
    from kb.ingestion import CodeConnector, ConfluenceConnector
    from kb.organization import route_chunks
    from kb.understanding import chunk_document, classify_document

    assert classify_query("authenticateUser") == QueryType.IDENTIFIER_LOOKUP
    assert classify_query("How does customer authentication work?") == QueryType.CONCEPTUAL
    assert classify_query("JWTAuthenticationFilter throws a 403 on refresh") == QueryType.MIXED

    store = LocalVectorStore()
    bm25 = BM25Index()
    chunk_text_by_id: dict[str, str] = {}
    all_bm25_chunks = []

    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    java_doc_type = classify_document(java)
    java_chunks = chunk_document(java, java_doc_type)
    for chunk in java_chunks:
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, java_doc_type))
        chunk_text_by_id[chunk.chunk_id] = chunk.text
    vector_targets, bm25_targets = route_chunks([(c, java_doc_type) for c in java_chunks])
    all_bm25_chunks.extend(bm25_targets)

    page = ConfluenceConnector().fetch_since()[0]
    page_doc_type = classify_document(page)
    for chunk in chunk_document(page, page_doc_type):
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(page, chunk, page_doc_type))
        chunk_text_by_id[chunk.chunk_id] = chunk.text

    bm25.build(all_bm25_chunks)

    # identifier lookup -> BM25-dominant, exact method match wins
    results = retrieve("invalidateSession", store, bm25, top_k=1)
    assert results[0][0] == "git-AuthenticationService.java-3"

    # conceptual question -> vector-dominant, no BM25 index needed
    results = retrieve("How does authentication work?", store, bm25, top_k=1)
    assert results

    context = assemble_context(results, chunk_text_by_id)
    assert context
    print("retrieval demo OK")


if __name__ == "__main__":
    demo()
