"""Agent memory: episodic (what happened) and semantic (what is known).

    episodic  one row per interaction: question, final answer, status, the
              sources it cited, when. Searched by relevance + recency, or
              listed newest-first. Refusals are recorded too: "we asked this
              before and the KB had nothing" is itself worth remembering.
    semantic  verified facts distilled from episodes (consolidation). Only a
              claim that passed the answer guard (cited, anchors present,
              judge-entailed, not a hedge) becomes a fact. Repeats reinforce
              the existing fact instead of duplicating it.

Both are searched with the KB's own retrieval path, not a new one: hybrid
BM25 + vector (kb.retrieval.retrieve) -> cross-encoder (kb.reranking) ->
a gate, so an unrelated memory is never returned just because it was the
"closest" one. The gate passes a memory if EITHER signal clears its bar:
  - cross-encoder relevance >= EVIDENCE_GATE (same bar as live retrieval), or
  - embedding cosine >= COSINE_GATE[backend].
The second signal is needed because the MS-MARCO cross-encoder scores ~0 for
a paraphrase that shares no words with a short fact ("price estimate kept"
vs "fare quote cached ... 3-minute TTL"), while bge ranks it first. Measured
live 2026-11-19 on 12 paraphrases / 15 unrelated queries: 0.665 passes 11/12
true matches and 0/15 unrelated. No bar for `hash`: its cosine is word
overlap, not meaning.
    # ponytail: one bar calibrated on 27 queries; re-measure on real user
    # queries, or swap in a paraphrase-trained re-ranker, before trusting it.

Scope and safety:
- Every row is owned by (agent, user). One user never sees another's memory:
  facts came from pages read under *that* user's Confluence grant.
- A fact remembers the version (content hash) of each page it was verified
  against. When a later read sees that page changed, its facts are dropped
  (drop_stale) - memory never outlives its evidence.
- Recalled memory is a hint for the agent, never a citable source: answers
  are still grounded in, and cited to, live sources.
- Default store is in-memory (data residency: no Confluence content persisted). A
  file path makes it durable - opt-in, once data residency allows it.
- The audit log gets hashes and counts only, never question/answer text.

    # ponytail: search embeds nothing at query time except the query, but scans
    # all of one owner's rows linearly; move to a vector index per owner if a
    # single user's memory grows past ~10k rows.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from kb.audit_log import HashChainLogger
from kb.embedding_storage import LocalVectorStore, cosine_similarity, embed_many, embed_query, embedding_backend
from kb.grounding import EVIDENCE_GATE, GroundingResult
from kb.organization import BM25Index
from kb.reranking import rerank
from kb.retrieval import retrieve
from kb.understanding import Chunk

SHORTLIST = 20
COSINE_GATE = {"local": 0.665}  # bge-small-en-v1.5; see module docstring
RECENCY_HALF_LIFE_DAYS = 7.0  # an episode's recency weight halves every week
RECENCY_WEIGHT = 0.2  # episodic score = 0.8 * relevance + 0.2 * recency
_CITATION = re.compile(r"\s*\[S\d+\]")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, at TEXT NOT NULL, question TEXT NOT NULL,
    answer TEXT NOT NULL, status TEXT NOT NULL, sources TEXT NOT NULL, vector TEXT, backend TEXT);
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, text TEXT NOT NULL, sources TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, hits INTEGER NOT NULL, vector TEXT, backend TEXT);
CREATE INDEX IF NOT EXISTS episodes_owner ON episodes(owner, at);
CREATE INDEX IF NOT EXISTS facts_owner ON facts(owner);
"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _owner(agent: str, user: str) -> str:
    return _sha(f"{agent}\x00{user}")[:32]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def source_key(title: str, url: str | None) -> str:
    return url or f"title:{title}"


def _fact_text(claim: str) -> str:
    return _CITATION.sub("", claim).strip()


class MemoryStore:
    def __init__(self, path: str = ":memory:", audit: HashChainLogger | None = None):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()  # one connection shared by a threaded server
        self._audit = audit

    def _log(self, event: dict) -> None:
        if self._audit is not None:
            self._audit.append({"event": "kb_memory", **event})

    # ---- write -------------------------------------------------------------

    def record(self, agent: str, user: str, question: str, result: GroundingResult,
               sources: list[dict], at: datetime | None = None) -> dict:
        """Store one episode and consolidate its verified claims into facts.

        sources: what the answer could cite - {label, title, url, version}.
        Returns {"episode_id", "facts_added", "facts_reinforced"}."""
        owner, at = _owner(agent, user), at or _now()
        by_label = {s["label"]: s for s in sources}
        cited = sorted({label for c in result.claims if c.supported for label in c.citations})
        episode_sources = [{k: by_label[label][k] for k in ("title", "url")} for label in cited if label in by_label]
        episode_id = _sha(f"{owner}{at.isoformat()}{question}")[:24]
        text = f"{question}\n{result.answer}"

        added = reinforced = 0
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?)",
                (episode_id, owner, at.isoformat(), question, result.answer, result.status,
                 json.dumps(episode_sources), json.dumps(embed_many([text])[0]), embedding_backend()))
            for claim in result.claims:
                refs = [by_label[c] for c in claim.citations if c in by_label]
                if not claim.supported or claim.disclaimer or not refs:
                    continue  # only guard-verified, cited, non-hedge claims become knowledge
                fact = _fact_text(claim.text)
                fact_id = _sha(f"{owner}{' '.join(fact.lower().split())}")[:24]
                fact_sources = {source_key(r["title"], r["url"]): {"title": r["title"], "url": r["url"],
                                                                     "version": r["version"]} for r in refs}
                row = self._db.execute("SELECT sources FROM facts WHERE id=?", (fact_id,)).fetchone()
                if row:
                    merged = {**json.loads(row["sources"]), **fact_sources}
                    self._db.execute("UPDATE facts SET hits=hits+1, last_seen=?, sources=? WHERE id=?",
                                     (at.isoformat(), json.dumps(merged), fact_id))
                    reinforced += 1
                else:
                    self._db.execute(
                        "INSERT INTO facts VALUES (?,?,?,?,?,?,?,?,?)",
                        (fact_id, owner, fact, json.dumps(fact_sources), at.isoformat(), at.isoformat(), 1,
                         json.dumps(embed_many([fact])[0]), embedding_backend()))
                    added += 1
        self._log({"action": "record", "agent": agent, "owner": owner, "episode": episode_id,
                   "status": result.status, "facts_added": added, "facts_reinforced": reinforced})
        return {"episode_id": episode_id, "facts_added": added, "facts_reinforced": reinforced}

    def drop_stale(self, agent: str, user: str, page_versions: dict[str, str]) -> int:
        """page_versions: source_key -> content hash of the page as just read.
        Any fact verified against a different version of one of those pages is deleted."""
        owner, dropped = _owner(agent, user), []
        with self._lock, self._db:
            for row in self._db.execute("SELECT id, sources FROM facts WHERE owner=?", (owner,)).fetchall():
                srcs = json.loads(row["sources"])
                if any(k in page_versions and s["version"] != page_versions[k] for k, s in srcs.items()):
                    dropped.append(row["id"])
            self._db.executemany("DELETE FROM facts WHERE id=?", [(i,) for i in dropped])
        if dropped:
            self._log({"action": "drop_stale", "agent": agent, "owner": owner, "facts_dropped": len(dropped)})
        return len(dropped)

    def forget(self, agent: str, user: str) -> None:
        """Erase everything held for this agent+user (right to erasure)."""
        owner = _owner(agent, user)
        with self._lock, self._db:
            self._db.execute("DELETE FROM episodes WHERE owner=?", (owner,))
            self._db.execute("DELETE FROM facts WHERE owner=?", (owner,))
        self._log({"action": "forget", "agent": agent, "owner": owner})

    def purge_episodes(self, older_than_days: float) -> int:
        """Retention: episodes expire; the facts consolidated from them stay
        (they are still tied to - and invalidated by - their source pages)."""
        cutoff = (_now() - timedelta(days=older_than_days)).isoformat()
        with self._lock, self._db:
            n = self._db.execute("DELETE FROM episodes WHERE at < ?", (cutoff,)).rowcount
        self._log({"action": "purge_episodes", "older_than_days": older_than_days, "episodes_deleted": n})
        return n

    # ---- search ------------------------------------------------------------

    def _rows(self, table: str, owner: str, text_sql: str, since: datetime | None = None) -> list[sqlite3.Row]:
        sql = f"SELECT *, {text_sql} AS search_text FROM {table} WHERE owner=?"  # noqa: S608 - table/text_sql are internal constants
        args: list = [owner]
        if since is not None:
            sql, args = sql + " AND at >= ?", args + [since.isoformat()]
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
            # Rows embedded under another backend live in a different vector space: re-embed them once.
            stale = [r for r in rows if r["backend"] != embedding_backend()]
            if stale:
                with self._db:
                    for r, v in zip(stale, embed_many([r["search_text"] for r in stale])):
                        self._db.execute(f"UPDATE {table} SET vector=?, backend=? WHERE id=?",  # noqa: S608
                                         (json.dumps(v), embedding_backend(), r["id"]))
                rows = self._db.execute(sql, args).fetchall()
        return rows

    def _rank(self, query: str, rows: list[sqlite3.Row], top_k: int) -> list[tuple[sqlite3.Row, float]]:
        """Hybrid shortlist -> cross-encoder -> gate. Returns (row, relevance 0-1), best first;
        relevance = max(cross-encoder score, cosine) so a paraphrase match is not ranked as ~0."""
        if not rows:
            return []
        store, bm25 = LocalVectorStore(), BM25Index()
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            store.upsert(r["id"], json.loads(r["vector"]), {"id": r["id"]})
        bm25.build([Chunk(chunk_id=r["id"], artifact_id=r["id"], seq=0, text=r["search_text"]) for r in rows])
        shortlist = retrieve(query, store, bm25, top_k=SHORTLIST)
        reranked = rerank(query, shortlist, {r["id"]: r["search_text"] for r in rows}, top_k=len(shortlist))
        cos_gate, qv = COSINE_GATE.get(embedding_backend()), embed_query(query)
        kept = []
        for cid, ce, _ in reranked:
            cos = cosine_similarity(qv, json.loads(by_id[cid]["vector"]))
            if ce >= EVIDENCE_GATE or (cos_gate is not None and cos >= cos_gate):
                kept.append((by_id[cid], max(ce, cos) if cos_gate is not None else ce))
        kept.sort(key=lambda k: (-k[1], k[0]["id"]))
        return kept[:top_k]

    def search_facts(self, agent: str, user: str, query: str, top_k: int = 5) -> list[dict]:
        owner = _owner(agent, user)
        hits = self._rank(query, self._rows("facts", owner, "text"), top_k)
        self._log({"action": "search_facts", "agent": agent, "owner": owner, "query_hash": _sha(query)[:16],
                   "hits": len(hits)})
        return [{"id": r["id"], "fact": r["text"], "sources": list(json.loads(r["sources"]).values()),
                 "hits": r["hits"], "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                 "relevance": round(rel, 4)} for r, rel in hits]

    def search_episodes(self, agent: str, user: str, query: str = "", top_k: int = 5,
                        since: datetime | None = None) -> list[dict]:
        """With a query: relevant episodes, gated, ranked 0.8*relevance + 0.2*recency.
        Without one: the most recent episodes (optionally since a time)."""
        owner, now = _owner(agent, user), _now()
        rows = self._rows("episodes", owner, "question || char(10) || answer", since)
        if query.strip():
            scored = []
            for r, rel in self._rank(query, rows, top_k=len(rows)):
                age_days = (now - datetime.fromisoformat(r["at"])).total_seconds() / 86400
                recency = math.pow(0.5, max(age_days, 0) / RECENCY_HALF_LIFE_DAYS)
                scored.append((r, rel, (1 - RECENCY_WEIGHT) * rel + RECENCY_WEIGHT * recency))
            scored.sort(key=lambda s: (-s[2], s[0]["id"]))
        else:
            scored = [(r, None, None) for r in sorted(rows, key=lambda r: r["at"], reverse=True)]
        out = [{"id": r["id"], "at": r["at"], "question": r["question"], "answer": r["answer"],
                "status": r["status"], "sources": json.loads(r["sources"]),
                "relevance": None if rel is None else round(rel, 4),
                "score": None if score is None else round(score, 4)} for r, rel, score in scored[:top_k]]
        self._log({"action": "search_episodes", "agent": agent, "owner": owner,
                   "query_hash": _sha(query)[:16] if query else None, "hits": len(out)})
        return out
