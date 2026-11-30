"""Only the pure row-shaping function is tested here — LakebaseResponseCache
needs a real Postgres connection pool, which this machine doesn't have."""
import json

from kb.databricks.lakebase_response_cache import _row_from_entry


def test_row_from_entry_shape():
    row = _row_from_entry("k1", "query text", "response text", ["a2", "a1"], "model-v1")
    assert row["cache_key"] == "k1"
    assert row["query"] == "query text"
    assert json.loads(row["source_artifact_ids"]) == ["a1", "a2"]  # sorted for consistent JSONB containment matching
    assert row["model_version"] == "model-v1"
    assert "cached_at" in row
