"""Lakebase-backed response cache — same interface as
kb.response_cache.LocalResponseCache (get/put/invalidate_by_artifact), a
real Postgres table instead of an in-memory dict, per the user's own
"is it better to integrate within Lakebase" call: fast OLTP lookup is
exactly Lakebase's job, not the KB's.

Invalidation uses Postgres's JSONB containment operator (`@>`) against
`source_artifact_ids` rather than a separate join table — one column
holds the provenance list, one operator finds every cache row that
depends on a given artifact.

# ponytail: UNTESTED against a real workspace, same caveat as every other
# databricks/ module. `_row_from_entry` is pure and unit-tested without a
# live connection.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS kb_response_cache (
    cache_key TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    response TEXT NOT NULL,
    source_artifact_ids JSONB NOT NULL,
    model_version TEXT NOT NULL,
    cached_at TEXT NOT NULL
)
"""
_GIN_INDEX_DDL = "CREATE INDEX IF NOT EXISTS kb_response_cache_artifacts_idx ON kb_response_cache USING GIN(source_artifact_ids)"


def _row_from_entry(cache_key: str, query: str, response: str, source_artifact_ids: list[str], model_version: str) -> dict[str, Any]:
    return {
        "cache_key": cache_key,
        "query": query,
        "response": response,
        "source_artifact_ids": json.dumps(sorted(source_artifact_ids)),
        "model_version": model_version,
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }


class LakebaseResponseCache:
    def __init__(self, pool):
        self._pool = pool
        with self._pool.connection() as conn:
            conn.execute(_TABLE_DDL)
            conn.execute(_GIN_INDEX_DDL)

    def get(self, cache_key: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT query, response, source_artifact_ids, model_version, cached_at FROM kb_response_cache WHERE cache_key = %s",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        query, response, source_artifact_ids, model_version, cached_at = row
        return {
            "query": query, "response": response, "source_artifact_ids": source_artifact_ids,
            "model_version": model_version, "cached_at": cached_at,
        }

    def put(self, cache_key: str, query: str, response: str, source_artifact_ids: list[str], model_version: str) -> None:
        row = _row_from_entry(cache_key, query, response, source_artifact_ids, model_version)
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO kb_response_cache (cache_key, query, response, source_artifact_ids, model_version, cached_at)
                VALUES (%(cache_key)s, %(query)s, %(response)s, %(source_artifact_ids)s, %(model_version)s, %(cached_at)s)
                ON CONFLICT (cache_key) DO UPDATE SET
                    response = EXCLUDED.response, source_artifact_ids = EXCLUDED.source_artifact_ids,
                    model_version = EXCLUDED.model_version, cached_at = EXCLUDED.cached_at
                """,
                row,
            )

    def invalidate_by_artifact(self, artifact_id: str) -> int:
        with self._pool.connection() as conn:
            result = conn.execute(
                "DELETE FROM kb_response_cache WHERE source_artifact_ids @> %s", (json.dumps([artifact_id]),)
            )
            return result.rowcount
