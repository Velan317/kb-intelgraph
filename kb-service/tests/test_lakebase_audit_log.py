"""Only the pure hash function is tested here — LakebaseAuditLog itself
needs a real Postgres connection pool, which this machine doesn't have."""
from kb.audit_log import GENESIS_HASH
from kb.databricks.lakebase_audit_log import compute_entry_hash


def test_hash_is_deterministic():
    h1 = compute_entry_hash(0, "2026-08-28T00:00:00Z", {"verdict": "cleared"}, GENESIS_HASH)
    h2 = compute_entry_hash(0, "2026-08-28T00:00:00Z", {"verdict": "cleared"}, GENESIS_HASH)
    assert h1 == h2


def test_hash_is_sensitive_to_event_content():
    h1 = compute_entry_hash(0, "2026-08-28T00:00:00Z", {"verdict": "cleared"}, GENESIS_HASH)
    h2 = compute_entry_hash(0, "2026-08-28T00:00:00Z", {"verdict": "rejected"}, GENESIS_HASH)
    assert h1 != h2


def test_hash_is_sensitive_to_prev_hash():
    h1 = compute_entry_hash(1, "2026-08-28T00:00:00Z", {"verdict": "cleared"}, GENESIS_HASH)
    h2 = compute_entry_hash(1, "2026-08-28T00:00:00Z", {"verdict": "cleared"}, "a" * 64)
    assert h1 != h2


def test_hash_is_order_independent_on_event_keys():
    h1 = compute_entry_hash(0, "t", {"a": 1, "b": 2}, GENESIS_HASH)
    h2 = compute_entry_hash(0, "t", {"b": 2, "a": 1}, GENESIS_HASH)
    assert h1 == h2  # canonical serialization sorts keys
