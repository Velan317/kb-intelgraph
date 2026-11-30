"""Only the pure row-shaping function is tested here — the two classes
need a real Postgres connection pool, which this machine doesn't have."""
from kb.audit_log import HashChainLogger
from kb.databricks.lakebase_state import _row_from_artifact
from kb.security_validation import IngestionArtifact, validate_artifact


def test_row_from_artifact_shape(tmp_path):
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    artifact = IngestionArtifact(
        artifact_id="a1", filename="config.txt", source="jira",
        content=b"aws_key=AKIAABCDEFGHIJKLMNOP", declared_content_type="text/plain",
    )
    result = validate_artifact(artifact, audit)
    row = _row_from_artifact(artifact, result)

    assert row["artifact_id"] == "a1"
    assert row["verdict"] == "rejected"  # AWS key leak is CRITICAL severity, auto-reject
    assert row["content"] == "aws_key=AKIAABCDEFGHIJKLMNOP"
    assert "sensitive_data" in row["findings"]  # JSON-encoded findings list
