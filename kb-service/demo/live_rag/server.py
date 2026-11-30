"""Live demo server for the HW-KB RAG. One requirement in, every pipeline stage
runs for real against live Confluence (via the KB's own MCP client), results
and a stage-by-stage trace out.

    cd demo/live_rag && ../../.venv/bin/python server.py      # http://127.0.0.1:8765

Nothing here re-implements pipeline logic: M2-M7, the zero-trust gateway and
the audit chain are the production modules in src/kb, called as-is. M8
(LLM answer) is not built, so the UI shows the exact context it would receive.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
# Real semantic embeddings for the live demo (local model, nothing leaves the
# machine). Set before any indexing so one process never mixes vector spaces.
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
SHORTLIST = 20  # retrieval candidates handed to the cross-encoder re-ranker
# Chunk vectors keyed by content hash: an unchanged chunk is never re-embedded
# across queries (embedding is ~95% of compute). A changed page hashes differently.
# ponytail: unbounded in-process dict; LRU or a persisted store if the corpus grows.
VECTOR_CACHE: dict[str, list[float]] = {}

import uploads  # noqa: E402
from confluence_mcp import fetch_pages  # noqa: E402
from kb import local_models  # noqa: E402
from kb.file_intake import MAX_UPLOAD_BYTES, IntakeRefused  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402
from kb.bronze_storage import BronzeStore, ReviewQueue  # noqa: E402
from kb.embedding_storage import LocalVectorStore, build_payload, embed_many, embedding_backend  # noqa: E402
from kb.generation import LLM_MODEL, chat, format_sources, generate_answer  # noqa: E402
from kb.grounding import EVIDENCE_GATE, GroundingResult, enforce, evidence_gate, verify  # noqa: E402
from kb.reranking import rerank  # noqa: E402
from kb.organization import BM25Index, route_chunks  # noqa: E402
from kb.retrieval import _WEIGHTS, assemble_context, classify_query  # noqa: E402
from kb.security_validation import IngestionArtifact, Verdict, validate_artifact  # noqa: E402
from kb.understanding import chunk_document, classify_document  # noqa: E402
from kb.zerotrust.gateway import AccessDenied, KBGateway  # noqa: E402
from kb.zerotrust.spiffe_id import parse_spiffe_id  # noqa: E402
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid  # noqa: E402

PORT = 8765
STATE = REPO / "data" / "live_demo"
STATE.mkdir(parents=True, exist_ok=True)
AUDIT = HashChainLogger(STATE / "audit.jsonl")
BRONZE = BronzeStore(STATE / "bronze.jsonl")
REVIEW = ReviewQueue(STATE / "review_queue.jsonl")

# Zero-trust identities: the Requirement Agent is in the policy; a second,
# validly-signed identity is not, to show default-deny on demand.
CA_CERT, CA_KEY = generate_trust_bundle("kb.vkatos.internal")
GATEWAY = KBGateway([CA_CERT], AUDIT)
IDENTITIES = {
    name: issue_leaf_svid(parse_spiffe_id(f"spiffe://kb.vkatos.internal/agent/{name}"), CA_CERT, CA_KEY)[0]
    for name in ("requirement-agent", "unregistered-service")
}


def embed_cached(texts: list[str]) -> list[list[float]]:
    keys = [hashlib.sha256(t.encode()).hexdigest() for t in texts]
    missing = list({k: t for k, t in zip(keys, texts) if k not in VECTOR_CACHE}.items())
    for (k, _), vector in zip(missing, embed_many([t for _, t in missing])):
        VECTOR_CACHE[k] = vector
    return [VECTOR_CACHE[k] for k in keys]


BASELINE_PROMPT = "You are a helpful assistant. Answer the user's question using the provided context."


def run_query(requirement: str, identity: str, top_k: int, session_id: str | None = None, mode: str = "guarded") -> dict:
    t0 = time.perf_counter()
    stages: dict = {}

    # Authorize BEFORE touching Confluence: a denied caller must not cost a
    # single live fetch. Same PEP + policy the gateway uses, logged to the chain.
    try:
        GATEWAY._authorize(IDENTITIES[identity], resource="kb.retrieval", action="retrieve")
    except AccessDenied as exc:
        AUDIT.verify()
        empty = {"ms": 0, "site": "", "cql": {"strict": "(not sent)", "loose": "(not sent)"}, "terms": [],
                 "hit_counts": {}, "fetched": 0}
        return {
            "requirement": requirement, "stages": {
                "m1": empty, "m2": {"ms": 0, "verdicts": []}, "m4_m6": {"ms": 0, "chunks": 0, "vector": 0, "bm25": 0},
                "m8": {"ms": 0, "status": "refused", "refusal_reason": "access denied", "answer": "", "claims": []},
                "m7": {"ms": 0, "identity": identity, "decision": f"deny — {exc}", "query_type": "-",
                       "weights": {"vector": "-", "bm25": "-"}}},
            "hits": [], "llm_context": "", "total_ms": _ms(t0),
            "audit": {"chain_verified": True, "entries": sum(1 for _ in open(STATE / "audit.jsonl"))},
        }

    # M1 — live source: Confluence through the KB's own MCP client
    t = time.perf_counter()
    fetched = asyncio.run(fetch_pages(requirement))
    pages = {f"confluence-{p['id']}": p for p in fetched["pages"]}
    stages["m1"] = {
        "ms": _ms(t), "site": fetched["site"], "cql": fetched["cql"], "terms": fetched["terms"],
        "hit_counts": fetched["hit_counts"], "fetched": len(pages),
    }

    # M2 + M3 — real threat scans, cleared -> Bronze, anything else -> review queue
    t = time.perf_counter()
    cleared, verdicts = [], []
    for aid, p in pages.items():
        artifact = IngestionArtifact(
            artifact_id=aid, filename=f"{p['id']}.txt", source="confluence",
            content=f"{p['title']}\n\n{p['body']}".encode(), declared_content_type="text/plain",
        )
        result = validate_artifact(artifact, AUDIT)
        (BRONZE if result.verdict == Verdict.CLEARED else REVIEW).append(artifact, result)
        verdicts.append({"artifact_id": aid, "title": p["title"], "match": p["match"], "verdict": result.verdict.value,
                         "chars": len(p["body"]), "findings": [f.detail for f in result.findings]})
        if result.verdict == Verdict.CLEARED:
            cleared.append(artifact)
    stages["m2"] = {"ms": _ms(t), "verdicts": verdicts}

    # M4 - M6 — classify, chunk, route, embed, index
    t = time.perf_counter()
    store, bm25, text_by_id, routed = LocalVectorStore(), BM25Index(), {}, []
    for artifact in cleared:
        doc_type = classify_document(artifact)
        for chunk in chunk_document(artifact, doc_type):
            text_by_id[chunk.chunk_id] = chunk.text
            routed.append((chunk, doc_type))
    by_id = {a.artifact_id: a for a in cleared}
    cached_before = len(VECTOR_CACHE)
    for (chunk, doc_type), vector in zip(routed, embed_cached([c.text for c, _ in routed])):
        store.upsert(chunk.chunk_id, vector, build_payload(by_id[chunk.artifact_id], chunk, doc_type))
    # Session uploads join the same index: already scanned, chunked and embedded at upload time
    meta = {aid: {"title": p["title"], "space": p["space"], "url": p["url"], "source": "confluence", "page": None}
            for aid, p in pages.items()}
    files = uploads.session_files(session_id, AUDIT)
    for f in files:
        for (chunk, page_no), vector in zip(f.chunks, f.vectors):
            store.upsert(chunk.chunk_id, vector, {"artifact_id": chunk.artifact_id, "source": "upload"})
            text_by_id[chunk.chunk_id] = chunk.text
            meta[chunk.artifact_id] = {"title": f.name, "space": "Your upload", "url": None, "source": "upload", "page": page_no}
    vector_targets, bm25_targets = route_chunks(routed)
    bm25.build(bm25_targets)
    sizes = [len(c.text) for c, _ in routed] or [0]
    stages["m4_m6"] = {"ms": _ms(t), "chunks": len(routed), "vector": len(vector_targets), "bm25": len(bm25_targets),
                       "upload_files": len(files), "upload_chunks": sum(len(f.chunks) for f in files),
                       "chunk_chars": {"min": min(sizes), "max": max(sizes)}, "newly_embedded": len(VECTOR_CACHE) - cached_before,
                       "embedding": local_models.EMBEDDING_MODEL if embedding_backend() == "local" else "hash stand-in"}

    # Zero-trust gateway + M7 — certificate check, policy, hybrid shortlist, then cross-encoder re-rank
    t = time.perf_counter()
    qtype = classify_query(requirement)
    vw, bw = _WEIGHTS[qtype]
    try:
        shortlist = GATEWAY.retrieve(IDENTITIES[identity], requirement, store, bm25, top_k=SHORTLIST)
        decision = "allow"
    except AccessDenied as exc:
        shortlist, decision = [], f"deny — {exc}"
    retrieve_ms = _ms(t)
    t = time.perf_counter()
    results = rerank(requirement, shortlist, text_by_id, top_k=top_k)
    stages["m7"] = {"ms": retrieve_ms, "identity": identity, "decision": decision, "query_type": qtype.value,
                    "weights": {"vector": vw, "bm25": bw}, "shortlist": len(shortlist),
                    "rerank_ms": _ms(t), "reranker": local_models.RERANK_MODEL}

    hits = []
    for chunk_id, relevance, payload in results:
        m = meta[payload["artifact_id"]]
        hits.append({"chunk_id": chunk_id, "relevance": round(relevance, 4), "retrieval_rank": payload["retrieval_rank"],
                     "retrieval_score": payload["retrieval_score"], "title": m["title"], "space": m["space"],
                     "url": m["url"], "source": m["source"], "page": m["page"], "text": text_by_id[chunk_id]})

    # M8 — evidence gate -> constrained generation -> claim verification -> enforcement
    t = time.perf_counter()
    best = max((h["relevance"] for h in hits), default=0.0)
    sources = {f"S{i}": h["text"] for i, h in enumerate(hits, start=1)}
    raw_answer = ""
    if mode == "baseline":
        # Comparison only: typical built-in RAG — same retrieval and model, plain
        # prompt, no evidence gate, no enforcement. Claims are still *measured*
        # by the verifier, but nothing is removed or refused.
        raw_answer = chat(BASELINE_PROMPT, f"CONTEXT:\n\n{format_sources([(f'S{i}', _source_label(h), h['text']) for i, h in enumerate(hits, start=1)])}\n\nQUESTION: {requirement}")
        claims = verify(raw_answer, sources) if decision == "allow" else []
        result = GroundingResult("answered", raw_answer, claims)
    elif not allow_answer(decision, best):
        result = GroundingResult("refused", "", [], f"evidence gate: best passage relevance {best:.2f} < {EVIDENCE_GATE}")
    else:
        raw_answer = generate_answer(requirement, [(f"S{i}", _source_label(h), h["text"]) for i, h in enumerate(hits, start=1)])
        result = enforce(raw_answer, sources)
    AUDIT.append({"event": "m8_answer", "status": result.status, "reason": result.refusal_reason,
                  "claims": len(result.claims), "removed": sum(not c.supported for c in result.claims),
                  "sources": [h["chunk_id"] for h in hits]})
    stages["m8"] = {
        "ms": _ms(t), "model": LLM_MODEL, "status": result.status, "refusal_reason": result.refusal_reason,
        "answer": result.answer, "raw_answer": raw_answer, "best_relevance": round(best, 4),
        "claims": [{"text": c.text, "supported": c.supported, "citations": c.citations, "anchors": c.anchors,
                    "reasons": c.reasons, "disclaimer": c.disclaimer, "auto_cited": c.auto_cited} for c in result.claims],
    }

    AUDIT.verify()
    return {
        "requirement": requirement, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stages": stages, "hits": hits, "llm_context": assemble_context(results, text_by_id),
        "audit": {"chain_verified": True, "entries": sum(1 for _ in open(STATE / "audit.jsonl"))},
        "total_ms": _ms(t0),
    }


def _source_label(hit: dict) -> str:
    if hit["source"] == "upload":
        return f"uploaded file {hit['title']}" + (f", page {hit['page']}" if hit["page"] else "")
    return f"Confluence page {hit['title']}"


def allow_answer(decision: str, best_relevance: float) -> bool:
    return decision == "allow" and evidence_gate(best_relevance)


def _ms(t: float) -> int:
    return round((time.perf_counter() - t) * 1000)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = (Path(__file__).parent / "index.html").read_bytes()
        self._send(200, body, "text/html; charset=utf-8")

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/upload"):
            return self._upload()
        try:
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requirement = str(req.get("requirement", "")).strip()[:2000]
            identity = req.get("identity") if req.get("identity") in IDENTITIES else "requirement-agent"
            if not requirement:
                raise ValueError("requirement is empty")
            sid = req.get("session_id") if uploads.valid_session_id(req.get("session_id")) else None
            out = run_query(requirement, identity, max(1, min(int(req.get("top_k", 5)), 10)), sid)
            self._send(200, json.dumps(out).encode(), "application/json")
        except Exception as exc:  # surfaced to the UI, never swallowed
            self._send(500, json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode(), "application/json")

    def _upload(self) -> None:
        """Raw file bytes in the body; X-KB-Session / X-KB-Identity / X-Filename headers."""
        sid, identity = self.headers.get("X-KB-Session"), self.headers.get("X-KB-Identity", "requirement-agent")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            if not uploads.valid_session_id(sid):
                raise IntakeRefused("missing or malformed session id")
            if length > MAX_UPLOAD_BYTES:  # refused before reading a byte of the body
                raise IntakeRefused(f"files must be at most {MAX_UPLOAD_BYTES // 1_000_000} MB")
            GATEWAY._authorize(IDENTITIES.get(identity, IDENTITIES["unregistered-service"]), resource="kb.upload", action="write")
            name = unquote(self.headers.get("X-Filename", "upload"))
            out = uploads.ingest(sid, name, self.rfile.read(length), AUDIT, embed_cached)
            self._send(200, json.dumps(out).encode(), "application/json")
        except (IntakeRefused, AccessDenied) as exc:
            self.close_connection = True  # an oversized body may be unread
            self._send(422 if isinstance(exc, IntakeRefused) else 403, json.dumps({"error": str(exc)}).encode(), "application/json")
        except Exception as exc:  # surfaced, never swallowed
            self._send(500, json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode(), "application/json")

    def do_DELETE(self):  # noqa: N802
        sid = self.headers.get("X-KB-Session")
        if not uploads.valid_session_id(sid):
            return self._send(422, b'{"error": "missing or malformed session id"}', "application/json")
        removed = uploads.remove(sid, self.headers.get("X-File-Id"), AUDIT)
        self._send(200, json.dumps({"removed": removed}).encode(), "application/json")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}", flush=True)


if __name__ == "__main__":
    local_models.embedding_model(), local_models.rerank_model()  # load once at start, not on the first query
    print(f"KB RAG live demo on http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
