"""Computes a real metrics snapshot by actually running the pipeline
against persisted local data — every number here comes from executing the
code, not from placeholder/example figures. Run directly to regenerate
`data/metrics_snapshot.json`:

    PYTHONPATH=src .venv/bin/python src/kb/metrics.py
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from kb.audit_log import HashChainLogger
from kb.bronze_storage import BronzeStore, ReviewQueue
from kb.dependency_cascade import cascade_reprocess
from kb.embedding_storage import LocalVectorStore, build_payload, embed
from kb.ingestion import CodeConnector, ConfluenceConnector, JiraConnector, ReleaseEvent, ReleaseGatedTrigger
from kb.organization import BM25Index, hash_chunk, is_bm25_eligible, normalize_metadata, route_chunks
from kb.pipeline import run_ingestion_and_storage
from kb.retrieval import assemble_context, classify_query, retrieve
from kb.understanding import build_relationship_graph, chunk_document, classify_document, extract_entities

DATA_DIR = Path(__file__).parent.parent.parent / "data"


def _run_pipeline() -> tuple[list, HashChainLogger, BronzeStore, ReviewQueue]:
    """Ingests every fixture through M1->M2->M3 into persisted local files.

    Clears prior snapshot state first — this is a regeneratable metrics
    tool, not a production audit trail, so each run reflects exactly one
    fresh ingestion rather than accumulating duplicates across regens."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("trigger_marker.txt", "audit.jsonl", "bronze.jsonl", "review_queue.jsonl"):
        (DATA_DIR / name).unlink(missing_ok=True)

    release = ReleaseEvent(release_id=datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S"), released_at=datetime.now(timezone.utc).isoformat())
    trigger = ReleaseGatedTrigger(DATA_DIR / "trigger_marker.txt")
    audit = HashChainLogger(DATA_DIR / "audit.jsonl")
    bronze = BronzeStore(DATA_DIR / "bronze.jsonl")
    review_queue = ReviewQueue(DATA_DIR / "review_queue.jsonl")

    results = run_ingestion_and_storage(
        release_event=release, trigger=trigger, jira=JiraConnector(), confluence=ConfluenceConnector(),
        audit=audit, bronze=bronze, review_queue=review_queue, code=CodeConnector(),
    )
    return results, audit, bronze, review_queue


def _understanding_and_organization_metrics(cleared_artifacts) -> dict:
    all_source_artifacts = JiraConnector().fetch_since() + ConfluenceConnector().fetch_since() + CodeConnector().fetch_since()
    by_id = {a.artifact_id: a for a in all_source_artifacts}

    doc_type_counts: Counter[str] = Counter()
    chunk_counts_by_doctype: Counter[str] = Counter()
    all_chunks_with_doctype = []
    entities_by_artifact: dict[str, set[str]] = {}
    vector_store = LocalVectorStore()
    bm25 = BM25Index()

    for record in cleared_artifacts:
        artifact = by_id.get(record["artifact_id"])
        if artifact is None:
            continue
        doc_type = classify_document(artifact)
        doc_type_counts[doc_type.value] += 1
        chunks = chunk_document(artifact, doc_type)
        chunk_counts_by_doctype[doc_type.value] += len(chunks)
        all_chunks_with_doctype.extend((c, doc_type) for c in chunks)

        entities: set[str] = set()
        for chunk in chunks:
            entities |= extract_entities(chunk)
            vector_store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(artifact, chunk, doc_type))
        entities_by_artifact[artifact.artifact_id] = entities

    vector_targets, bm25_targets = route_chunks(all_chunks_with_doctype)
    bm25.build(bm25_targets)
    graph = build_relationship_graph(entities_by_artifact)
    linked_artifacts = sum(1 for neighbors in graph.values() if neighbors)

    partition_counts: Counter[str] = Counter()
    for record in cleared_artifacts:
        artifact = by_id.get(record["artifact_id"])
        if artifact is not None:
            partition_counts[normalize_metadata(artifact)] += 1

    return {
        "doc_type_counts": dict(doc_type_counts),
        "chunk_counts_by_doctype": dict(chunk_counts_by_doctype),
        "total_chunks": len(all_chunks_with_doctype),
        "vector_routed_chunks": len(vector_targets),
        "bm25_routed_chunks": len(bm25_targets),
        "partition_counts": dict(partition_counts),
        "unique_entities": len(set().union(*entities_by_artifact.values())) if entities_by_artifact else 0,
        "linked_artifacts": linked_artifacts,
        "relationship_graph": {k: sorted(v) for k, v in graph.items()},
    }, vector_store, bm25, graph


def _retrieval_sample_latency(vector_store: LocalVectorStore, bm25: BM25Index) -> dict:
    sample_queries = ["authenticateUser", "invalidateSession", "How does authentication work?", "billing retry idempotency"]
    samples = []
    for query in sample_queries:
        t0 = time.perf_counter()
        results = retrieve(query, vector_store, bm25, top_k=3)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        samples.append(
            {"query": query, "query_type": classify_query(query).value, "elapsed_ms": round(elapsed_ms, 3), "result_count": len(results)}
        )
    return {"sample_queries": samples}


def _synthetic_scale_benchmark() -> dict:
    """Same linear-scan measurement used earlier in the conversation —
    characterizes the CURRENT local stand-in's scaling, on synthetic data,
    not the fixture corpus above. Kept separate so it's never confused
    with real-dataset numbers."""
    from kb.understanding import Chunk

    points = []
    for n in (1_000, 10_000, 50_000):  # 200_000 point omitted from the regenerable snapshot — ~3s, too slow to run on every regen
        store = LocalVectorStore()
        idx = BM25Index()
        chunks = []
        for i in range(n):
            text = f"chunk number {i} about invoice retry billing authentication service token {i % 37}"
            store.upsert(f"c{i}", embed(text), {"source": "synthetic"})
            chunks.append(Chunk(chunk_id=f"c{i}", artifact_id="synthetic", seq=i, text=text))
        idx.build(chunks)
        q = embed("authentication service token lookup")
        t0 = time.perf_counter()
        store.search(q, top_k=5)
        vector_ms = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        idx.search("authentication service token")
        bm25_ms = (time.perf_counter() - t0) * 1000
        points.append({"n_chunks": n, "vector_query_ms": round(vector_ms, 2), "bm25_query_ms": round(bm25_ms, 2)})
    return {"points": points}


def generate_snapshot() -> dict:
    results, audit, bronze, review_queue = _run_pipeline()
    verdict_counts = Counter(r.verdict.value for r in results)
    findings_by_check: Counter[str] = Counter()
    for r in results:
        for f in r.findings:
            findings_by_check[f.check] += 1

    audit_ok = True
    try:
        audit.verify()
    except Exception:
        audit_ok = False

    cleared = bronze.read_all()
    understanding_org, vector_store, bm25, graph = _understanding_and_organization_metrics(cleared)
    retrieval = _retrieval_sample_latency(vector_store, bm25)

    changed_id = next(iter(graph), None)
    cascade_sample = None
    if changed_id and graph.get(changed_id):
        affected = cascade_reprocess(changed_id, graph)
        cascade_sample = {"changed_artifact_id": changed_id, "affected_artifact_ids": sorted(affected)}

    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ingestion": {
            "total_ingested": len(results),
            "by_source": dict(Counter(r.artifact_id.split("-")[0] for r in results)),
        },
        "security_validation": {
            "verdict_counts": dict(verdict_counts),
            "findings_by_check": dict(findings_by_check),
            "quarantine_rate": round((verdict_counts.get("quarantined", 0) + verdict_counts.get("rejected", 0)) / max(len(results), 1), 4),
        },
        "storage": {
            "bronze_count": len(cleared),
            "review_queue_count": len(review_queue.read_all()),
            "audit_entry_count": len(audit.path.read_text().splitlines()),
            "audit_chain_intact": audit_ok,
        },
        "understanding_and_organization": understanding_org,
        "embedding_storage": {"vector_store_size": understanding_org["vector_routed_chunks"], "embedding_dim": 128},
        "retrieval": retrieval,
        "dependency_cascade_sample": cascade_sample,
        "synthetic_scale_benchmark": _synthetic_scale_benchmark(),
    }
    return snapshot


def _emit_to_lakebase_if_configured(snapshot: dict) -> None:
    """No-op unless LAKEBASE_HOST is set — untested either way (no live
    Postgres instance available), but never breaks the local-only path."""
    if not os.environ.get("LAKEBASE_HOST"):
        print("LAKEBASE_HOST not set — skipping Lakebase emit, local snapshot only")
        return
    from kb.databricks.lakebase_connection import build_connection_pool
    from kb.databricks.lakebase_metrics import LakebaseMetricsStore

    pool = build_connection_pool()
    LakebaseMetricsStore(pool).emit(snapshot)
    print("emitted snapshot to Lakebase (kb_metrics_snapshots)")


def main() -> None:
    snapshot = generate_snapshot()
    out_path = DATA_DIR / "metrics_snapshot.json"
    out_path.write_text(json.dumps(snapshot, indent=2))
    print(f"wrote {out_path} ({out_path.stat().st_size} bytes)")
    _emit_to_lakebase_if_configured(snapshot)


if __name__ == "__main__":
    main()
