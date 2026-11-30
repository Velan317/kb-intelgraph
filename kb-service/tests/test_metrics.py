from kb.metrics import generate_snapshot


def test_snapshot_has_expected_shape_and_sane_totals():
    snapshot = generate_snapshot()

    assert snapshot["ingestion"]["total_ingested"] == 9
    assert snapshot["storage"]["bronze_count"] + snapshot["storage"]["review_queue_count"] == 9
    assert snapshot["storage"]["audit_chain_intact"] is True
    assert snapshot["understanding_and_organization"]["total_chunks"] > 0
    assert len(snapshot["retrieval"]["sample_queries"]) == 4
    assert all(q["elapsed_ms"] >= 0 for q in snapshot["retrieval"]["sample_queries"])
