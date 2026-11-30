"""Lakebase-backed review queue + ingestion-trigger state.

Both are OLTP-shaped (point lookups, in-place updates) — exactly what
Lakebase is for, unlike Bronze's append-only history (which goes to Delta
instead, see delta_bronze_store.py). This is also where Lakebase earns its
keep over the local JSONL stand-ins: `mark_resolved` is a real update-in-
place the file-based `ReviewQueue` never supported.

# ponytail: UNTESTED against a real workspace, same caveat as the other
# databricks/ modules. `_row_from_artifact` is a pure function and IS
# unit-tested without a live connection.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from kb.security_validation import IngestionArtifact, ScanResult

_REVIEW_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS kb_review_queue (
    artifact_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    source TEXT NOT NULL,
    policy_tag TEXT NOT NULL,
    content TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings JSONB NOT NULL,
    stored_at TEXT NOT NULL,
    resolved BOOLEAN NOT NULL DEFAULT FALSE
)
"""

_TRIGGER_STATE_DDL = """
CREATE TABLE IF NOT EXISTS kb_ingestion_trigger_state (
    trigger_name TEXT PRIMARY KEY,
    last_release_id TEXT NOT NULL
)
"""


def _row_from_artifact(artifact: IngestionArtifact, result: ScanResult) -> dict[str, Any]:
    return {
        "artifact_id": artifact.artifact_id,
        "filename": artifact.filename,
        "source": artifact.source,
        "policy_tag": result.policy_tag,
        "content": artifact.content.decode("utf-8", errors="replace"),
        "verdict": result.verdict.value,
        "findings": json.dumps([f.model_dump() for f in result.findings]),
        "stored_at": datetime.now(timezone.utc).isoformat(),
    }


class LakebaseReviewQueue:
    def __init__(self, pool):
        self._pool = pool
        with self._pool.connection() as conn:
            conn.execute(_REVIEW_QUEUE_DDL)

    def append(self, artifact: IngestionArtifact, result: ScanResult) -> None:
        row = _row_from_artifact(artifact, result)
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO kb_review_queue
                    (artifact_id, filename, source, policy_tag, content, verdict, findings, stored_at)
                VALUES (%(artifact_id)s, %(filename)s, %(source)s, %(policy_tag)s, %(content)s,
                        %(verdict)s, %(findings)s, %(stored_at)s)
                ON CONFLICT (artifact_id) DO UPDATE SET
                    verdict = EXCLUDED.verdict, findings = EXCLUDED.findings,
                    stored_at = EXCLUDED.stored_at, resolved = FALSE
                """,
                row,
            )

    def mark_resolved(self, artifact_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE kb_review_queue SET resolved = TRUE WHERE artifact_id = %s", (artifact_id,))

    def list_unresolved(self) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT artifact_id, filename, source, policy_tag, verdict, findings, stored_at "
                "FROM kb_review_queue WHERE resolved = FALSE ORDER BY stored_at"
            ).fetchall()
        columns = ("artifact_id", "filename", "source", "policy_tag", "verdict", "findings", "stored_at")
        return [dict(zip(columns, row)) for row in rows]


class LakebaseTriggerState:
    def __init__(self, pool, trigger_name: str = "release_gated_batch"):
        self._pool = pool
        self._trigger_name = trigger_name
        with self._pool.connection() as conn:
            conn.execute(_TRIGGER_STATE_DDL)

    def _last_release_id(self) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT last_release_id FROM kb_ingestion_trigger_state WHERE trigger_name = %s", (self._trigger_name,)
            ).fetchone()
        return row[0] if row else None

    def should_run(self, release_id: str) -> bool:
        return release_id != self._last_release_id()

    def mark_processed(self, release_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO kb_ingestion_trigger_state (trigger_name, last_release_id)
                VALUES (%s, %s)
                ON CONFLICT (trigger_name) DO UPDATE SET last_release_id = EXCLUDED.last_release_id
                """,
                (self._trigger_name, release_id),
            )
