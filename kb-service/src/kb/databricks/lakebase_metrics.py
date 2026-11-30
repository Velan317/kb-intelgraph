"""Lakebase-backed metrics store — the KB emits each run's snapshot here
instead of (or in addition to) the local JSON file, so a dashboard reading
from Lakebase sees real pipeline output rather than a file on this laptop.

# ponytail: UNTESTED against a real workspace, same caveat as every other
# databricks/ module — no live Postgres instance to run this against.
# `_row_from_snapshot` is pure and unit-tested without a connection.

Not a live push channel to a browser page — see the conversation this was
built in for why a claude.ai Artifact can't poll Lakebase directly. This is
the KB-side half: something with real credentials (a Databricks Job, App,
or this script run manually) writes here; a dashboard generator reads
`latest()` and re-embeds it, same shape as reading the local file.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS kb_metrics_snapshots (
    run_id BIGSERIAL PRIMARY KEY,
    generated_at TEXT NOT NULL,
    snapshot JSONB NOT NULL
)
"""


def _row_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "generated_at": snapshot.get("generated_at", datetime.now(timezone.utc).isoformat()),
        "snapshot": json.dumps(snapshot),
    }


class LakebaseMetricsStore:
    def __init__(self, pool):
        self._pool = pool
        with self._pool.connection() as conn:
            conn.execute(_TABLE_DDL)

    def emit(self, snapshot: dict[str, Any]) -> None:
        row = _row_from_snapshot(snapshot)
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO kb_metrics_snapshots (generated_at, snapshot) VALUES (%(generated_at)s, %(snapshot)s)",
                row,
            )

    def latest(self) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT snapshot FROM kb_metrics_snapshots ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None
