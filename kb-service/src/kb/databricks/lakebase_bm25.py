"""Lakebase-backed replacement for kb.organization.BM25Index, using
Postgres's built-in full-text search (tsvector/ts_rank/plainto_tsquery).

# ponytail: honesty flag, not just a swap-in note — Postgres's `ts_rank` is
# NOT the Okapi BM25 algorithm. It's a simpler TF-based ranking without
# BM25's document-length normalization or saturating term-frequency curve.
# For the restricted scope this serves (Java/SQL/YAML identifier lookups —
# a small slice of total volume, per the engagement's own decision), the
# practical difference is usually small: both favor exact rare-term
# matches. If ranking quality on this path ever matters more precisely,
# the upgrade path is a real BM25-capable search service (Elasticsearch/
# OpenSearch, flagged earlier as the "external service" option), not more
# Postgres tuning.

# ponytail: UNTESTED against a real workspace, same caveat as the other
# databricks/ modules. `_row_from_chunk` is pure and unit-tested without a
# live connection.
"""
from __future__ import annotations

from kb.understanding import Chunk

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS kb_lexical_index (
    chunk_id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    tsv TSVECTOR NOT NULL
)
"""
_GIN_INDEX_DDL = "CREATE INDEX IF NOT EXISTS kb_lexical_index_tsv_idx ON kb_lexical_index USING GIN(tsv)"


def _row_from_chunk(chunk: Chunk) -> dict[str, str]:
    return {"chunk_id": chunk.chunk_id, "artifact_id": chunk.artifact_id, "raw_text": chunk.text}


class LakebaseLexicalIndex:
    def __init__(self, pool):
        self._pool = pool
        with self._pool.connection() as conn:
            conn.execute(_TABLE_DDL)
            conn.execute(_GIN_INDEX_DDL)

    def build(self, chunks: list[Chunk]) -> None:
        """Upserts every chunk — restricted-scope filtering (Java/SQL/YAML
        only) happens upstream in kb.organization.route_chunks, same as the
        in-memory BM25Index."""
        with self._pool.connection() as conn:
            for chunk in chunks:
                row = _row_from_chunk(chunk)
                conn.execute(
                    """
                    INSERT INTO kb_lexical_index (chunk_id, artifact_id, raw_text, tsv)
                    VALUES (%(chunk_id)s, %(artifact_id)s, %(raw_text)s, to_tsvector('english', %(raw_text)s))
                    ON CONFLICT (chunk_id) DO UPDATE SET
                        raw_text = EXCLUDED.raw_text, tsv = EXCLUDED.tsv
                    """,
                    row,
                )

    def search(self, query: str, top_k: int = 5) -> list[tuple[str, float]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT chunk_id, ts_rank(tsv, plainto_tsquery('english', %(query)s)) AS score
                FROM kb_lexical_index
                WHERE tsv @@ plainto_tsquery('english', %(query)s)
                ORDER BY score DESC
                LIMIT %(top_k)s
                """,
                {"query": query, "top_k": top_k},
            ).fetchall()
        return [(chunk_id, score) for chunk_id, score in rows]
