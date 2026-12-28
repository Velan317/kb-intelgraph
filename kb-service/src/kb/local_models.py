"""Locally-run semantic models for M6 (embedding) and M7 (re-ranking).

Both run in-process on CPU via ONNX Runtime (fastembed) — no API call, so no
document content leaves the machine (data residency: real content stays out of any
external LLM/embedding call). Model weights are downloaded once from Hugging
Face and cached under KB_MODEL_CACHE (default ~/.cache/kb-models).

These are a real, working stand-in for the production embedding/re-ranking
endpoint, not the approved one: once a model is approved (model approval), swap the
two loaders below for that endpoint — callers only see `embed_*`/`rerank`.

    # ponytail: loaded lazily once per process (~1-2 s each); fine for one
    # server, move to a model-serving endpoint for many workers.
"""
from __future__ import annotations

import hashlib
import os
import threading
import sqlite3
from array import array
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"  # 384-dim, 512-token window, ~67 MB
# cross-encoder; KB_RERANK_MODEL swaps it (e.g. BAAI/bge-reranker-v2-m3-int8, ~0.6 GB, much stronger on paraphrases)
RERANK_MODEL = os.environ.get("KB_RERANK_MODEL", "Xenova/ms-marco-MiniLM-L-6-v2")


def _cache_dir() -> str:
    path = Path(os.environ.get("KB_MODEL_CACHE", Path.home() / ".cache" / "kb-models"))
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _threads() -> int | None:
    """KB_MODEL_THREADS caps CPU threads per model (several workers on one machine); unset = all cores."""
    n = os.environ.get("KB_MODEL_THREADS")
    return int(n) if n else None


@lru_cache(maxsize=1)
def embedding_model():
    from fastembed import TextEmbedding

    return TextEmbedding(EMBEDDING_MODEL, cache_dir=_cache_dir(), threads=_threads())


@lru_cache(maxsize=1)
def rerank_model():
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    return TextCrossEncoder(RERANK_MODEL, cache_dir=_cache_dir(), threads=_threads())


# Small batches: fastembed defaults (256 embed / 64 rerank) at 512 tokens need several GB of
# attention activations per batch; 16 keeps peak memory well under 1 GB with identical scores.
BATCH = 16


# Passage vectors by text hash, for kb.precompute's local opt-in only (keep=True): a page read again embeds nothing.
# float32 arrays, ~1.6 KB each, so the cap is ~30 MB. The answer path never fills it: passages read live for a request are
# embedded with keep=False (kb.agent_kb_layer), so no body-derived vector outlives the request (map-only rule).
# ponytail: per-process LRU; a shared vector store (AI Search) replaces it when agents scale out.
VECTOR_CACHE = 20_000
_vectors: OrderedDict[bytes, array] = OrderedDict()


@lru_cache(maxsize=1)
def _vector_db() -> sqlite3.Connection | None:
    """KB_VECTOR_DB: a file that keeps passage vectors across processes, filled ahead of time by
    kb.precompute when pages change. Unset (default): memory only. Vectors are derived from page
    text, so the file must live inside the client environment (data residency) - in production, a
    Delta/AI Search index; this SQLite file is the local stand-in."""
    path = os.environ.get("KB_VECTOR_DB")
    if not path or os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("DATABRICKS_RUNTIME_VERSION"):
        return None  # never on Databricks: these vectors are derived from page bodies, and only the map may be stored there
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute("CREATE TABLE IF NOT EXISTS vec (key BLOB PRIMARY KEY, model TEXT, v BLOB)")
    db.execute("CREATE TABLE IF NOT EXISTS passage (key BLOB, page TEXT, PRIMARY KEY (key, page))")
    return db


# One lock for the shared vector file connection, the passage cache and the page index: requests run in worker threads.
# ponytail: embedding runs under it too (one batch at a time); split the compute out if embedding becomes the bottleneck.
_LOCK = threading.RLock()


def _key(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def map_passages(page_texts: dict[str, list[str]]) -> None:
    """kb.precompute: which page each stored passage vector belongs to, so nearest_pages can pick
    pages by meaning. A page embedded again drops its old passages first. No KB_VECTOR_DB: nothing."""
    db = _vector_db()
    if db is None:
        return
    with _LOCK:
        for page, texts in page_texts.items():
            db.execute("DELETE FROM passage WHERE page = ?", (page,))
            db.executemany("INSERT OR IGNORE INTO passage VALUES (?, ?)", [(_key(t), page) for t in texts])
        db.commit()


def purge_pages(keep: set[str]) -> int:
    """The pre-embed job: forget the pages no longer in the graph, and the vectors no remaining page points at.
    Returns how many pages were forgotten. No KB_VECTOR_DB: nothing."""
    db = _vector_db()
    if db is None:
        return 0
    with _LOCK:
        gone = [(p,) for (p,) in db.execute("SELECT DISTINCT page FROM passage") if p not in keep]
        if gone:
            db.executemany("DELETE FROM passage WHERE page = ?", gone)
            db.execute("DELETE FROM vec WHERE key NOT IN (SELECT key FROM passage)")
            db.commit()
    return len(gone)


_page_index: list = [None, None]  # [stamp of the passage table, (matrix, page means, page starts, page ids)]


def _pages_by_vector():
    with _LOCK:
        return _pages_by_vector_locked()


def _pages_by_vector_locked():
    db = _vector_db()
    if db is None:
        return None
    stamp = db.execute("SELECT count(*), max(rowid) FROM passage").fetchone()
    if stamp != _page_index[0]:  # first use, or kb.precompute mapped pages since: load again
        import numpy as np
        rows = db.execute("SELECT p.page, v.v FROM passage p JOIN vec v ON v.key = p.key WHERE v.model = ? ORDER BY p.page",
                          (EMBEDDING_MODEL,)).fetchall()
        index = None
        if rows:
            # ponytail: every passage vector in memory, compared by brute force (25k passages = 38 MB, ~5 ms).
            # A vector index (Databricks Vector Search) replaces this well before a million passages.
            matrix = np.frombuffer(b"".join(v for _, v in rows), dtype=np.float32).reshape(len(rows), -1)
            starts = [i for i, (page, _) in enumerate(rows) if i == 0 or page != rows[i - 1][0]]
            means = np.add.reduceat(matrix, starts, axis=0)
            means /= np.maximum(np.linalg.norm(means, axis=1, keepdims=True), 1e-9)
            index = (matrix, means, starts, [rows[i][0] for i in starts])
        _page_index[:] = [stamp, index]
    return _page_index[1]


def nearest_pages(question: str, n: int = 30) -> list[str]:
    """Ids of the n pages closest in meaning to the question, best first; [] when no page has been
    mapped (kb.precompute not run). A page scores its best passage plus its average passage: the best
    passage alone misses pages whose answer is worded unlike the question, the average alone misses a
    detail deep in a long page. Right page in the top 3, development sets (lab + held-out 3 / held-out 4):
    best passage 63/71 and 13/40, average 62/71 and 19/40, the sum 68/71 and 22/40."""
    index = _pages_by_vector()
    if index is None:
        return []
    import numpy as np
    matrix, means, starts, ids = index
    q = np.asarray(embed_query(question), dtype=np.float32)
    score = np.maximum.reduceat(matrix @ q, starts) + means @ q
    return [ids[i] for i in np.argsort(-score)[:n]]


def embed_passages(texts: list[str], keep: bool = True) -> list[list[float]]:
    with _LOCK:
        if not keep:  # read live for one request: embedded, never cached or written
            return [v.tolist() for v in embedding_model().passage_embed(texts, batch_size=BATCH)] if texts else []
        return _embed_passages(texts)


def _embed_passages(texts: list[str]) -> list[list[float]]:
    keys = [_key(t) for t in texts]
    todo = {k: t for k, t in zip(keys, texts) if k not in _vectors}
    db = _vector_db()
    if todo and db is not None:
        marks = ",".join("?" * len(todo))
        for k, v in db.execute(f"SELECT key, v FROM vec WHERE model = ? AND key IN ({marks})", [EMBEDDING_MODEL, *todo]):
            _vectors[k] = array("f", v)
            del todo[k]
    if todo:
        for k, v in zip(todo, embedding_model().passage_embed(list(todo.values()), batch_size=BATCH)):
            _vectors[k] = array("f", v)
        if db is not None:
            db.executemany("INSERT OR REPLACE INTO vec VALUES (?, ?, ?)",
                           [(k, EMBEDDING_MODEL, _vectors[k].tobytes()) for k in todo])
            db.commit()
    out = []
    for k in keys:
        _vectors.move_to_end(k)
        out.append(_vectors[k].tolist())
    while len(_vectors) > VECTOR_CACHE:
        _vectors.popitem(last=False)
    return out


def embed_query(text: str) -> list[float]:
    # bge expects its retrieval instruction on the query side only; query_embed adds it
    return next(iter(embedding_model().query_embed([text]))).tolist()


def cross_encode(query: str, passages: list[str]) -> list[float]:
    """Raw relevance logits, one per passage (higher = more relevant)."""
    return [float(s) for s in rerank_model().rerank(query, passages, batch_size=BATCH)]
