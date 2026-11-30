"""Only the pure row-shaping function is tested here — LakebaseLexicalIndex
needs a real Postgres connection pool, which this machine doesn't have."""
from kb.databricks.lakebase_bm25 import _row_from_chunk
from kb.ingestion import CodeConnector
from kb.understanding import chunk_document, classify_document


def test_row_from_chunk_shape():
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    chunk = chunk_document(java, classify_document(java))[0]
    row = _row_from_chunk(chunk)
    assert row["chunk_id"] == chunk.chunk_id
    assert row["artifact_id"] == java.artifact_id
    assert row["raw_text"] == chunk.text
