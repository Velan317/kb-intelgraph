"""Only the pure row-shaping function is tested here — DeltaBronzeStore
needs a real Spark/Delta/Unity Catalog runtime, which this machine
doesn't have and can't meaningfully fake."""
from kb.audit_log import HashChainLogger
from kb.databricks.delta_bronze_store import _row_from_artifact
from kb.security_validation import IngestionArtifact, validate_artifact


def test_row_from_artifact_shape(tmp_path):
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    artifact = IngestionArtifact(
        artifact_id="a1", filename="notes.txt", source="confluence",
        content=b"ordinary documentation", declared_content_type="text/plain",
    )
    result = validate_artifact(artifact, audit)
    row = _row_from_artifact(artifact, result)

    assert row["artifact_id"] == "a1"
    assert row["verdict"] == "cleared"
    assert row["content"] == "ordinary documentation"
    assert "stored_at" in row
