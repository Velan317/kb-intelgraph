from kb.ingestion import CodeConnector, JiraConnector
from kb.organization import (
    BM25Index,
    hash_chunk,
    is_bm25_eligible,
    normalize_metadata,
    partition_chunks,
    route_chunks,
)
from kb.understanding import DocType, chunk_document, classify_document


def test_bm25_eligible_only_for_java_sql_yaml():
    assert is_bm25_eligible(DocType.JAVA_SOURCE) is True
    assert is_bm25_eligible(DocType.SQL_SCRIPT) is True
    assert is_bm25_eligible(DocType.YAML_CONFIG) is True
    assert is_bm25_eligible(DocType.JIRA_ISSUE) is False
    assert is_bm25_eligible(DocType.CONFLUENCE_PAGE) is False


def test_route_chunks_vector_gets_everything_bm25_gets_restricted_scope():
    jira = JiraConnector().fetch_since()[0]
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))

    jira_chunks = [(c, DocType.JIRA_ISSUE) for c in chunk_document(jira, DocType.JIRA_ISSUE)]
    java_chunks = [(c, DocType.JAVA_SOURCE) for c in chunk_document(java, DocType.JAVA_SOURCE)]

    vector_targets, bm25_targets = route_chunks(jira_chunks + java_chunks)
    assert len(vector_targets) == len(jira_chunks) + len(java_chunks)
    assert len(bm25_targets) == len(java_chunks)  # jira excluded, java included


def test_hash_chunk_is_stable_and_content_sensitive():
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    chunks = chunk_document(java, DocType.JAVA_SOURCE)
    h1 = hash_chunk(chunks[0])
    h2 = hash_chunk(chunks[0])
    assert h1 == h2
    assert h1 != hash_chunk(chunks[1])


def test_partition_by_lob_depth_one():
    jira = JiraConnector().fetch_since()[0]
    chunks = chunk_document(jira, DocType.JIRA_ISSUE)
    partitions = partition_chunks(chunks, {jira.artifact_id: normalize_metadata(jira)})
    assert set(partitions.keys()) == {"issue-tracker"}
    assert len(partitions["issue-tracker"]) == len(chunks)


def test_bm25_exact_identifier_match_wins():
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    chunks = chunk_document(java, classify_document(java))
    index = BM25Index()
    index.build(chunks)

    results = index.search("invalidateSession")
    assert results
    top_chunk_id = results[0][0]
    top_chunk = next(c for c in chunks if c.chunk_id == top_chunk_id)
    assert "invalidateSession" in top_chunk.text


def test_bm25_no_match_returns_empty():
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    chunks = chunk_document(java, classify_document(java))
    index = BM25Index()
    index.build(chunks)
    assert index.search("nonexistentTermXYZ") == []
