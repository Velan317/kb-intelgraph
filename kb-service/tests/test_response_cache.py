from kb.response_cache import LocalResponseCache, compute_cache_key, source_artifact_ids_from_results


def test_cache_key_deterministic_for_same_inputs():
    k1 = compute_cache_key("How does auth work?", "context text", "model-v1")
    k2 = compute_cache_key("How does auth work?", "context text", "model-v1")
    assert k1 == k2


def test_cache_key_normalizes_query_case_and_whitespace():
    k1 = compute_cache_key("How does auth work?", "context text", "model-v1")
    k2 = compute_cache_key("  HOW DOES AUTH WORK?  ", "context text", "model-v1")
    assert k1 == k2


def test_cache_key_changes_with_different_context():
    k1 = compute_cache_key("q", "context A", "model-v1")
    k2 = compute_cache_key("q", "context B", "model-v1")
    assert k1 != k2


def test_cache_key_changes_with_different_model_version():
    k1 = compute_cache_key("q", "context", "model-v1")
    k2 = compute_cache_key("q", "context", "model-v2")
    assert k1 != k2


def test_source_artifact_ids_extracted_and_deduped():
    results = [
        ("c1", 0.9, {"artifact_id": "a1"}),
        ("c2", 0.8, {"artifact_id": "a2"}),
        ("c3", 0.7, {"artifact_id": "a1"}),  # same artifact, different chunk
    ]
    assert source_artifact_ids_from_results(results) == ["a1", "a2"]


def test_put_and_get_round_trip():
    cache = LocalResponseCache()
    cache.put("k1", "query", "the answer", ["a1"], "model-v1")
    entry = cache.get("k1")
    assert entry["response"] == "the answer"
    assert entry["source_artifact_ids"] == ["a1"]


def test_get_miss_returns_none():
    cache = LocalResponseCache()
    assert cache.get("nonexistent") is None


def test_invalidate_by_artifact_removes_dependent_entries_only():
    cache = LocalResponseCache()
    cache.put("k1", "q1", "r1", ["a1"], "model-v1")
    cache.put("k2", "q2", "r2", ["a2"], "model-v1")
    cache.put("k3", "q3", "r3", ["a1", "a2"], "model-v1")  # depends on both

    removed = cache.invalidate_by_artifact("a1")
    assert removed == 2  # k1 and k3
    assert cache.get("k1") is None
    assert cache.get("k3") is None
    assert cache.get("k2") is not None  # unrelated entry survives


def test_invalidate_unknown_artifact_is_a_noop():
    cache = LocalResponseCache()
    cache.put("k1", "q", "r", ["a1"], "model-v1")
    assert cache.invalidate_by_artifact("nonexistent-artifact") == 0
    assert cache.get("k1") is not None
