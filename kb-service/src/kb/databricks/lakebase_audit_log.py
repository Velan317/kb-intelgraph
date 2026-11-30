"""Lakebase-backed replacement for kb.audit_log.HashChainLogger — same
tamper-evident hash-chain shape (append/verify), Postgres table instead of
a local JSONL file, per the Tier-1 migration (audit trail = OLTP data,
Lakebase's actual job).

# ponytail: UNTESTED against a real workspace, same caveat as
# lakebase_connection.py. The hash math itself (`compute_entry_hash`) is a
# pure function and IS unit-tested without a live connection — see
# tests/test_lakebase_audit_log.py.

Concurrency note: appends are serialized with a Postgres advisory
transaction lock (`pg_advisory_xact_lock`) so two concurrent writers can't
both read the same prev_hash/seq and produce two rows claiming the same
predecessor — the local HashChainLogger has this same race in principle
(single-process only, so it never surfaces there).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from kb.audit_log import GENESIS_HASH, ChainIntegrityError

_ADVISORY_LOCK_KEY = 8_401_001  # arbitrary constant, unique to this table's lock


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def compute_entry_hash(seq: int, timestamp: str, event: dict[str, Any], prev_hash: str) -> str:
    body = {"seq": seq, "timestamp": timestamp, "event": event, "prev_hash": prev_hash}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS kb_audit_log (
    seq BIGINT PRIMARY KEY,
    ts TEXT NOT NULL,
    event JSONB NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
)
"""


class LakebaseAuditLog:
    def __init__(self, pool):
        self._pool = pool
        with self._pool.connection() as conn:
            conn.execute(_TABLE_DDL)

    def append(self, event: dict[str, Any]) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            row = conn.execute("SELECT entry_hash, seq FROM kb_audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash, seq = (GENESIS_HASH, 0) if row is None else (row[0], row[1] + 1)
            timestamp = datetime.now(timezone.utc).isoformat()
            entry_hash = compute_entry_hash(seq, timestamp, event, prev_hash)
            conn.execute(
                "INSERT INTO kb_audit_log (seq, ts, event, prev_hash, entry_hash) VALUES (%s, %s, %s, %s, %s)",
                (seq, timestamp, json.dumps(event), prev_hash, entry_hash),
            )

    def verify(self) -> None:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT seq, ts, event, prev_hash, entry_hash FROM kb_audit_log ORDER BY seq").fetchall()
        prev_hash = GENESIS_HASH
        for seq, ts, event, row_prev_hash, entry_hash in rows:
            if row_prev_hash != prev_hash:
                raise ChainIntegrityError(f"seq {seq}: prev_hash does not match preceding entry")
            if compute_entry_hash(seq, ts, event, row_prev_hash) != entry_hash:
                raise ChainIntegrityError(f"seq {seq}: hash mismatch, log tampered or corrupted")
            prev_hash = entry_hash
