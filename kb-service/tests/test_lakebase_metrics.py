"""Only the pure row-shaping function is tested here — LakebaseMetricsStore
needs a real Postgres connection pool, which this machine doesn't have."""
import json

from kb.databricks.lakebase_metrics import _row_from_snapshot


def test_row_from_snapshot_shape():
    snapshot = {"generated_at": "2026-08-28T00:00:00+00:00", "ingestion": {"total_ingested": 9}}
    row = _row_from_snapshot(snapshot)
    assert row["generated_at"] == "2026-08-28T00:00:00+00:00"
    assert json.loads(row["snapshot"]) == snapshot


def test_row_from_snapshot_defaults_generated_at_if_missing():
    row = _row_from_snapshot({"foo": "bar"})
    assert row["generated_at"]  # some ISO timestamp, not empty
