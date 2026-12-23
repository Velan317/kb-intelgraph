"""M6 — Embedding & Storage: Unified Knowledge Store.

General (semantic) embedding only, matching Instance 1's decided scope —
code/summary/sparse embeddings stay dormant, not built here.

Two backends behind one interface (`embed`, `embed_many`, `embed_query`),
chosen by KB_EMBEDDING_BACKEND:
- `hash` (default): deterministic feature-hashing stand-in, NOT semantic —
  token-overlap similarity only (won't know "auth" and "login" are related).
  Kept as the default so the test suite stays offline and deterministic.
- `local`: a real semantic embedding model run on-machine (kb.local_models,
  bge-small-en-v1.5) — no content leaves the machine, so the data-residency constraint holds. Not the
  approved production endpoint (model approval still open); that swap happens inside
  kb.local_models, invisible to callers.

Vector store here is in-memory only, not file-persisted — nothing yet needs
it to survive across process runs (unlike Bronze/audit, which log durable
events). A real Databricks Vector Search client slots in behind the same
upsert/search interface later.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Callable

from kb import local_models
from kb.organization import hash_chunk, normalize_metadata
from kb.security_validation import IngestionArtifact
from kb.understanding import Chunk, DocType

EMBEDDING_DIM = 128
_TOKEN_PATTERN = re.compile(r"\w+")


def embedding_backend() -> str:
    """`hash` (default: deterministic, offline, what the test suite pins) or
    `local` (real semantic model, kb.local_models). Read per call so one
    process never mixes vector spaces by accident mid-run — set it once,
    before indexing. Unknown values fail loudly rather than fall back."""
    backend = os.environ.get("KB_EMBEDDING_BACKEND", "hash")
    if backend not in ("hash", "local"):
        raise ValueError(f"KB_EMBEDDING_BACKEND must be 'hash' or 'local', got {backend!r}")
    return backend


def embed(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Passage/document embedding."""
    if embedding_backend() == "local":
        return local_models.embed_passages([text])[0]
    return _hash_embed(text, dim)


def embed_many(texts: list[str], keep: bool = True) -> list[list[float]]:
    """Batch passage embedding — one model call instead of one per chunk. keep=False: content read live for one request;
    its vectors are neither cached nor written to the vector file."""
    if embedding_backend() == "local":
        return local_models.embed_passages(texts, keep)
    return [_hash_embed(t) for t in texts]


def embed_query(text: str) -> list[float]:
    """Query embedding — real models embed queries differently from passages."""
    if embedding_backend() == "local":
        return local_models.embed_query(text)
    return _hash_embed(text)


def _hash_embed(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    vector = [0.0] * dim
    for token in _TOKEN_PATTERN.findall(text.lower()):
        # MD5 only picks a vector slot for a word: not a security use, so bandit B324 is silenced here.
        digest = int(hashlib.md5(token.encode("utf-8")).hexdigest(), 16)  # nosec B324
        vector[digest % dim] += 1.0 if digest % 2 == 0 else -1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def build_payload(artifact: IngestionArtifact, chunk: Chunk, doc_type: DocType) -> dict:
    return {
        "artifact_id": artifact.artifact_id,
        "source": artifact.source,
        "doc_type": doc_type.value,
        "policy_tag": normalize_metadata(artifact),
        "version_hash": hash_chunk(chunk),
    }


class LocalVectorStore:
    """In-memory stand-in for Vector Search — same upsert/search shape."""

    def __init__(self):
        self._entries: dict[str, tuple[list[float], dict]] = {}

    def upsert(self, chunk_id: str, vector: list[float], payload: dict) -> None:
        self._entries[chunk_id] = (vector, payload)

    def search(
        self, query_vector: list[float], top_k: int = 5, metadata_filter: Callable[[dict], bool] | None = None
    ) -> list[tuple[str, float, dict]]:
        candidates = [
            (chunk_id, cosine_similarity(query_vector, vector), payload)
            for chunk_id, (vector, payload) in self._entries.items()
            if metadata_filter is None or metadata_filter(payload)
        ]
        return sorted(candidates, key=lambda c: c[1], reverse=True)[:top_k]


def demo() -> None:
    from kb.ingestion import CodeConnector, ConfluenceConnector
    from kb.understanding import chunk_document, classify_document

    store = LocalVectorStore()

    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    for chunk in chunk_document(java, classify_document(java)):
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, classify_document(java)))

    confluence_page = ConfluenceConnector().fetch_since()[0]
    for chunk in chunk_document(confluence_page, classify_document(confluence_page)):
        store.upsert(
            chunk.chunk_id, embed(chunk.text), build_payload(confluence_page, chunk, classify_document(confluence_page))
        )

    query_vec = embed("authenticateUser password check")
    results = store.search(query_vec, top_k=3)
    assert results
    assert results[0][0].startswith("git-AuthenticationService.java")  # closest lexical overlap

    filtered = store.search(query_vec, top_k=3, metadata_filter=lambda p: p["source"] == "confluence")
    assert all(p["source"] == "confluence" for _, _, p in filtered)
    print("embedding_storage demo OK")


if __name__ == "__main__":
    demo()
