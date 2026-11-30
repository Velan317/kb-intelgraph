from kb.embedding_storage import LocalVectorStore, build_payload, cosine_similarity, embed
from kb.ingestion import CodeConnector, ConfluenceConnector
from kb.understanding import chunk_document, classify_document


def test_embed_is_deterministic():
    v1 = embed("authenticateUser password check")
    v2 = embed("authenticateUser password check")
    assert v1 == v2


def test_embed_is_unit_length():
    v = embed("some arbitrary text with several distinct tokens")
    length = sum(x * x for x in v) ** 0.5
    assert abs(length - 1.0) < 1e-9


def test_cosine_similarity_higher_for_overlapping_text():
    base = embed("authenticateUser checks password and returns a JWT")
    close = embed("authenticateUser validates password before issuing JWT")
    far = embed("nightly billing retry job idempotency key")
    assert cosine_similarity(base, close) > cosine_similarity(base, far)


def test_vector_store_search_ranks_by_similarity():
    store = LocalVectorStore()
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    for chunk in chunk_document(java, classify_document(java)):
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, classify_document(java)))

    # single-token query keeps this deterministic: the tokenizer treats
    # "invalidateSession" as one glued word, present verbatim in exactly one
    # chunk, so hash-bucket noise from unrelated tokens can't interfere.
    results = store.search(embed("invalidateSession"), top_k=1)
    assert results[0][0] == "git-AuthenticationService.java-3"


def test_vector_store_metadata_filter():
    store = LocalVectorStore()
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    page = ConfluenceConnector().fetch_since()[0]
    for artifact in (java, page):
        for chunk in chunk_document(artifact, classify_document(artifact)):
            store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(artifact, chunk, classify_document(artifact)))

    filtered = store.search(embed("authentication"), top_k=10, metadata_filter=lambda p: p["source"] == "git")
    assert filtered
    assert all(p["source"] == "git" for _, _, p in filtered)


def test_build_payload_shape():
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    chunk = chunk_document(java, classify_document(java))[0]
    payload = build_payload(java, chunk, classify_document(java))
    assert payload["source"] == "git"
    assert payload["policy_tag"] == "source-code"
    assert payload["doc_type"] == "java_source"
    assert len(payload["version_hash"]) == 64  # sha256 hex
