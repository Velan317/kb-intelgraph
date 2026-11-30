"""Only the pure row-shaping and response-parsing functions are tested
here — VectorSearchStore needs a real Vector Search endpoint, which this
machine doesn't have."""
from kb.databricks.vector_search_store import _parse_results, _upsert_row


def test_upsert_row_shape():
    row = _upsert_row(
        "c1", [0.1, 0.2, 0.3],
        {"artifact_id": "a1", "source": "git", "doc_type": "java_source", "policy_tag": "source-code", "version_hash": "abc"},
    )
    assert row["chunk_id"] == "c1"
    assert row["embedding"] == [0.1, 0.2, 0.3]
    assert row["source"] == "git"


def test_upsert_row_missing_payload_keys_default_to_none():
    row = _upsert_row("c1", [0.1], {})
    assert row["artifact_id"] is None


def test_parse_results_matches_documented_data_array_shape():
    # data_array rows are [*column_values, score] per Databricks' documented shape
    response = {
        "result": {
            "data_array": [
                ["c1", "a1", "git", "java_source", "source-code", "abc", 0.87],
                ["c2", "a2", "confluence", "confluence_page", "documentation", "def", 0.42],
            ]
        }
    }
    columns = ["chunk_id", "artifact_id", "source", "doc_type", "policy_tag", "version_hash"]
    results = _parse_results(response, columns)

    assert len(results) == 2
    chunk_id, score, payload = results[0]
    assert chunk_id == "c1"
    assert score == 0.87
    assert payload["source"] == "git"
    assert "chunk_id" not in payload


def test_parse_results_empty_response():
    assert _parse_results({"result": {"data_array": []}}, ["chunk_id"]) == []
