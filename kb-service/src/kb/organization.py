"""M5 — Organization: Hash, Partition, Route (+ BM25 Indexing, restricted scope).

Partition depth = 1 for Instance 1 (LOB/policy-tag only, per the decided
scope) — the 5-tier hierarchy the platform allows is built but unused here.

BM25 restricted scope, per the engagement's own earlier decision: only
Java/SQL/YAML content gets a BM25 entry — that's where lexical exact-match
(identifiers, symbols, config keys) actually beats semantic search, per the
KB-design chat thread. Everything still gets routed to the vector store
regardless of type.

BM25 implemented from scratch (no installed ranking library) — the formula
is a couple dozen lines, not worth a dependency for.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

from kb.security_validation import IngestionArtifact, classify_policy_tag
from kb.understanding import Chunk, DocType

_TOKEN_PATTERN = re.compile(r"\w+")

_BM25_ELIGIBLE_DOCTYPES = {DocType.JAVA_SOURCE, DocType.SQL_SCRIPT, DocType.YAML_CONFIG}


def normalize_metadata(artifact: IngestionArtifact) -> str:
    """LOB/policy tag — the partition key at depth 1."""
    return classify_policy_tag(artifact)


def hash_chunk(chunk: Chunk) -> str:
    """Per-chunk version hash — a clean re-sync signal after each release:
    unchanged chunks hash identically and don't need re-embedding."""
    return hashlib.sha256(chunk.text.encode("utf-8")).hexdigest()


def partition_chunks(chunks: list[Chunk], partition_key_by_artifact: dict[str, str]) -> dict[str, list[Chunk]]:
    """Depth-1 partitioning: group chunks by their artifact's LOB/policy tag."""
    partitions: dict[str, list[Chunk]] = {}
    for chunk in chunks:
        key = partition_key_by_artifact[chunk.artifact_id]
        partitions.setdefault(key, []).append(chunk)
    return partitions


def is_bm25_eligible(doc_type: DocType) -> bool:
    return doc_type in _BM25_ELIGIBLE_DOCTYPES


def route_chunks(chunks_with_doctype: list[tuple[Chunk, DocType]]) -> tuple[list[Chunk], list[Chunk]]:
    """Every chunk goes to the vector store; only restricted-scope types also
    go to BM25."""
    vector_targets = [c for c, _ in chunks_with_doctype]
    bm25_targets = [c for c, dt in chunks_with_doctype if is_bm25_eligible(dt)]
    return vector_targets, bm25_targets


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_PATTERN.findall(text)]


class BM25Index:
    """Minimal Okapi BM25 over chunk text, keyed by chunk_id."""

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self._doc_tokens: dict[str, list[str]] = {}
        self._doc_freq: Counter[str] = Counter()
        self._avgdl = 0.0

    def build(self, chunks: list[Chunk]) -> None:
        self._doc_tokens = {c.chunk_id: _tokenize(c.text) for c in chunks}
        self._doc_freq = Counter()
        for tokens in self._doc_tokens.values():
            for term in set(tokens):
                self._doc_freq[term] += 1
        lengths = [len(t) for t in self._doc_tokens.values()]
        self._avgdl = (sum(lengths) / len(lengths)) if lengths else 0.0

    def _idf(self, term: str) -> float:
        n = len(self._doc_tokens)
        df = self._doc_freq.get(term, 0)
        return math.log((n - df + 0.5) / (df + 0.5) + 1)

    def search(self, query: str, top_k: int = 5) -> list[tuple[str, float]]:
        query_terms = _tokenize(query)
        scores: dict[str, float] = {}
        for chunk_id, tokens in self._doc_tokens.items():
            term_freq = Counter(tokens)
            doc_len = len(tokens)
            score = 0.0
            for term in query_terms:
                if term not in term_freq:
                    continue
                f = term_freq[term]
                denom = f + self.k1 * (1 - self.b + self.b * doc_len / (self._avgdl or 1))
                score += self._idf(term) * (f * (self.k1 + 1)) / denom
            if score > 0:
                scores[chunk_id] = score
        return sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]


def demo() -> None:
    from kb.ingestion import CodeConnector
    from kb.understanding import chunk_document, classify_document

    artifacts = CodeConnector().fetch_since()
    java = next(a for a in artifacts if a.filename.endswith(".java"))
    sql = next(a for a in artifacts if a.filename.endswith(".sql"))

    java_chunks = [(c, DocType.JAVA_SOURCE) for c in chunk_document(java, classify_document(java))]
    sql_chunks = [(c, DocType.SQL_SCRIPT) for c in chunk_document(sql, classify_document(sql))]

    vector_targets, bm25_targets = route_chunks(java_chunks + sql_chunks)
    assert len(vector_targets) == len(java_chunks) + len(sql_chunks)
    assert len(bm25_targets) == len(vector_targets)  # both types are BM25-eligible

    index = BM25Index()
    index.build([c for c, _ in java_chunks])
    results = index.search("authenticateUser")
    assert results and results[0][0] == "git-AuthenticationService.java-2"  # the authenticateUser method chunk

    partitions = partition_chunks(
        [c for c, _ in java_chunks], partition_key_by_artifact={java.artifact_id: normalize_metadata(java)}
    )
    assert list(partitions.keys()) == ["source-code"]
    print("organization demo OK")


if __name__ == "__main__":
    demo()
