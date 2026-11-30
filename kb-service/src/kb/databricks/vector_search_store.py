"""Databricks Vector Search-backed replacement for
kb.embedding_storage.LocalVectorStore — Direct Access Index (we already
compute our own vectors via `embed()`, so a Delta-Sync auto-embedding
index isn't the right index type here).

# ponytail: UNTESTED against a real workspace, same caveat as the other
# databricks/ modules — verified against current docs (Aug 2026), not
# against a live endpoint. `_upsert_row` and `_parse_results` are pure
# functions and ARE unit-tested against a synthetic response shape.

Interface note, not a bug: `LocalVectorStore.search()` takes an arbitrary
Python predicate (`metadata_filter: Callable[[dict], bool]`); a real
search index needs a serializable filter, not a closure. This store's
`search()` takes a `filters: dict[str, list]` instead (Vector Search's own
`{"column": ["value1", "value2"]}` shape) — callers with complex Python
predicates need to translate them to that shape, this one point doesn't
port over unchanged.
"""
from __future__ import annotations

from typing import Any

try:
    from databricks.ai_search.client import AISearchClient
except ImportError as exc:  # pragma: no cover - exercised only with the optional dep installed
    raise ImportError("vector_search_store requires databricks-ai-search — pip install -r requirements-databricks.txt") from exc

_PAYLOAD_COLUMNS = ["artifact_id", "source", "doc_type", "policy_tag", "version_hash"]


def _upsert_row(chunk_id: str, vector: list[float], payload: dict[str, Any]) -> dict[str, Any]:
    return {"chunk_id": chunk_id, "embedding": vector, **{k: payload.get(k) for k in _PAYLOAD_COLUMNS}}


def _parse_results(response: dict[str, Any], columns: list[str]) -> list[tuple[str, float, dict[str, Any]]]:
    """`data_array` rows are `[*column_values_in_order, score]` per the
    documented response shape — chunk_id is always the first requested column."""
    rows = response.get("result", {}).get("data_array", [])
    parsed = []
    for row in rows:
        *values, score = row
        record = dict(zip(columns, values))
        chunk_id = record.pop("chunk_id")
        parsed.append((chunk_id, float(score), record))
    return parsed


class VectorSearchStore:
    def __init__(self, endpoint_name: str, index_name: str, embedding_dim: int):
        self._client = AISearchClient()
        self._endpoint_name = endpoint_name
        self._index_name = index_name
        try:
            self._index = self._client.get_index(endpoint_name=endpoint_name, index_name=index_name)
        except Exception:
            self._index = self._client.create_direct_access_index(
                endpoint_name=endpoint_name,
                index_name=index_name,
                primary_key="chunk_id",
                embedding_dimension=embedding_dim,
                embedding_vector_column="embedding",
                schema={"chunk_id": "string", "embedding": "array<float>", **{c: "string" for c in _PAYLOAD_COLUMNS}},
            )

    def upsert(self, chunk_id: str, vector: list[float], payload: dict[str, Any]) -> None:
        self._index.upsert([_upsert_row(chunk_id, vector, payload)])

    def search(
        self, query_vector: list[float], top_k: int = 5, filters: dict[str, list] | None = None
    ) -> list[tuple[str, float, dict[str, Any]]]:
        columns = ["chunk_id", *_PAYLOAD_COLUMNS]
        response = self._index.similarity_search(
            query_vector=query_vector, columns=columns, num_results=top_k, filters=filters
        )
        return _parse_results(response, columns)
