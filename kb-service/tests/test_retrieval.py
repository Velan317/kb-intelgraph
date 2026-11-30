from kb.embedding_storage import LocalVectorStore, build_payload, embed
from kb.ingestion import CodeConnector, ConfluenceConnector
from kb.organization import BM25Index, route_chunks
from kb.retrieval import QueryType, assemble_context, classify_query, retrieve
from kb.understanding import chunk_document, classify_document


def test_classify_query_identifier_lookup():
    assert classify_query("authenticateUser") == QueryType.IDENTIFIER_LOOKUP
    assert classify_query("find InvoiceRepository.java") == QueryType.IDENTIFIER_LOOKUP


def test_classify_query_conceptual():
    assert classify_query("How does customer authentication work?") == QueryType.CONCEPTUAL
    assert classify_query("Explain the login flow") == QueryType.CONCEPTUAL


def test_classify_query_mixed():
    assert classify_query("JWTAuthenticationFilter throws a 403 on refresh") == QueryType.MIXED


def _build_store_and_index():
    store = LocalVectorStore()
    bm25 = BM25Index()
    chunk_text_by_id = {}
    bm25_chunks = []

    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    doc_type = classify_document(java)
    java_chunks = chunk_document(java, doc_type)
    for chunk in java_chunks:
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, doc_type))
        chunk_text_by_id[chunk.chunk_id] = chunk.text
    _, bm25_targets = route_chunks([(c, doc_type) for c in java_chunks])
    bm25_chunks.extend(bm25_targets)

    page = ConfluenceConnector().fetch_since()[0]
    page_doc_type = classify_document(page)
    for chunk in chunk_document(page, page_doc_type):
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(page, chunk, page_doc_type))
        chunk_text_by_id[chunk.chunk_id] = chunk.text

    bm25.build(bm25_chunks)
    return store, bm25, chunk_text_by_id


def test_identifier_query_finds_exact_method_chunk():
    store, bm25, _ = _build_store_and_index()
    results = retrieve("invalidateSession", store, bm25, top_k=1)
    assert results[0][0] == "git-AuthenticationService.java-3"


def test_conceptual_query_returns_results_without_bm25():
    store, bm25, _ = _build_store_and_index()
    results = retrieve("How does authentication work?", store, None, top_k=3)
    assert results


def test_retrieve_respects_metadata_filter():
    store, bm25, _ = _build_store_and_index()
    results = retrieve("authentication", store, bm25, top_k=10, metadata_filter=lambda p: p["source"] == "confluence")
    assert results
    assert all(p["source"] == "confluence" for _, _, p in results)


def test_assemble_context_joins_chunk_text():
    store, bm25, chunk_text_by_id = _build_store_and_index()
    results = retrieve("invalidateSession", store, bm25, top_k=1)
    context = assemble_context(results, chunk_text_by_id)
    assert "invalidateSession" in context


def test_retrieve_is_deterministic_across_repeated_calls():
    """Prompt caching (whichever LLM backend eventually provides it) keys
    on an exact prefix match -- if tied-score chunks reordered between
    calls, an identical repeat query would still miss the cache. Runs
    enough times that hash-randomized set iteration would have shown up
    as a flake if the fix weren't in place."""
    store, bm25, _ = _build_store_and_index()
    first = retrieve("authentication", store, bm25, top_k=10, metadata_filter=lambda p: p["source"] == "confluence")
    for _ in range(20):
        again = retrieve("authentication", store, bm25, top_k=10, metadata_filter=lambda p: p["source"] == "confluence")
        assert [r[0] for r in again] == [r[0] for r in first]


def test_tied_scores_break_ties_by_chunk_id_not_insertion_order():
    store = LocalVectorStore()
    # three chunks with identical vectors -> identical scores, forcing a tie
    same_vector = embed("shared content")
    for chunk_id in ("z-chunk", "a-chunk", "m-chunk"):
        store.upsert(chunk_id, same_vector, {"source": "confluence"})

    results = retrieve("shared content", store, None, top_k=3)
    assert [r[0] for r in results] == ["a-chunk", "m-chunk", "z-chunk"]  # deterministic: chunk_id order, not set-hash order
