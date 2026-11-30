from pathlib import Path

from kb.audit_log import HashChainLogger
from kb.dependency_cascade import cascade_and_invalidate_cache, cascade_reprocess, log_cascade
from kb.response_cache import LocalResponseCache


def test_cascade_finds_direct_neighbors_only():
    graph = {
        "a": {"b"},
        "b": {"a", "c"},
        "c": {"b"},
    }
    assert cascade_reprocess("a", graph, max_depth=1) == {"b"}


def test_cascade_respects_max_depth():
    graph = {
        "a": {"b"},
        "b": {"a", "c"},
        "c": {"b"},
    }
    assert cascade_reprocess("a", graph, max_depth=2) == {"b", "c"}


def test_cascade_unknown_artifact_returns_empty():
    graph = {"a": {"b"}, "b": {"a"}}
    assert cascade_reprocess("nonexistent", graph) == set()


def test_cascade_isolated_node_returns_empty():
    graph = {"a": set()}
    assert cascade_reprocess("a", graph) == set()


def test_log_cascade_is_logged_and_verifiable(tmp_path: Path):
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    log_cascade(audit, "a", {"b", "c"})
    audit.verify()
    records = tmp_path.joinpath("audit.jsonl").read_text().splitlines()
    assert len(records) == 1


def test_cascade_invalidates_cache_entries_for_changed_and_affected_artifacts(tmp_path: Path):
    graph = {"a": {"b"}, "b": {"a", "c"}, "c": {"b"}}
    cache = LocalResponseCache()
    cache.put("k1", "q1", "r1", ["a"], "model-v1")  # depends on the changed artifact itself
    cache.put("k2", "q2", "r2", ["b"], "model-v1")  # depends on a cascaded neighbor
    cache.put("k3", "q3", "r3", ["c"], "model-v1")  # unrelated at max_depth=1 (only direct neighbor "b" affected)

    audit = HashChainLogger(tmp_path / "audit.jsonl")
    result = cascade_and_invalidate_cache("a", graph, cache, audit, max_depth=1)

    assert result["affected_artifacts"] == {"b"}
    assert result["cache_entries_invalidated"] == {"a": 1, "b": 1}
    assert cache.get("k1") is None
    assert cache.get("k2") is None
    assert cache.get("k3") is not None  # "c" wasn't reached at depth 1

    audit.verify()
    records = tmp_path.joinpath("audit.jsonl").read_text().splitlines()
    assert len(records) == 2  # cascade event + invalidation event


def test_cascade_with_no_dependent_cache_entries_logs_no_invalidation_event(tmp_path: Path):
    graph = {"a": {"b"}, "b": {"a"}}
    cache = LocalResponseCache()  # empty, nothing to invalidate

    audit = HashChainLogger(tmp_path / "audit.jsonl")
    result = cascade_and_invalidate_cache("a", graph, cache, audit)

    assert result["cache_entries_invalidated"] == {}
    records = tmp_path.joinpath("audit.jsonl").read_text().splitlines()
    assert len(records) == 1  # only the cascade event, no invalidation event when nothing was invalidated
