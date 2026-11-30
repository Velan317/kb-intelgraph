"""M9 (partial) — Governance & Health Loop: Dependency-Aware Cascade.

Was dormant for Instance 1 ("no relationship graph active yet — nothing to
cascade"), per the diagram. M4's entity/relationship extraction unlocks it:
when one artifact changes, walk the shared-entity graph to find what else
might need reprocessing, instead of reprocessing the whole corpus.

Depth = 1 (direct neighbors only) by default, matching the depth-1
partitioning convention already used elsewhere in this build (M5) rather
than introducing a different default for this module alone.

Logged through the same hash-chained audit log every other module uses —
this is part of the cross-cutting governance layer, not its own island.
"""
from __future__ import annotations

from kb.audit_log import HashChainLogger


def cascade_reprocess(changed_artifact_id: str, graph: dict[str, set[str]], max_depth: int = 1) -> set[str]:
    if changed_artifact_id not in graph:
        return set()
    visited = {changed_artifact_id}
    frontier = {changed_artifact_id}
    affected: set[str] = set()
    for _ in range(max_depth):
        next_frontier: set[str] = set()
        for node in frontier:
            for neighbor in graph.get(node, set()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    next_frontier.add(neighbor)
                    affected.add(neighbor)
        frontier = next_frontier
        if not frontier:
            break
    return affected


def log_cascade(audit: HashChainLogger, changed_artifact_id: str, affected: set[str]) -> None:
    audit.append(
        {
            "event": "dependency_cascade",
            "changed_artifact_id": changed_artifact_id,
            "affected_artifact_ids": sorted(affected),
        }
    )


def cascade_and_invalidate_cache(
    changed_artifact_id: str, graph: dict[str, set[str]], cache, audit: HashChainLogger, max_depth: int = 1
) -> dict:
    """Response-cache invalidation rides on the same cascade rather than
    inventing its own staleness logic: any cached answer whose retrieved
    context depended on the changed artifact -- or on anything the
    cascade found downstream of it -- gets dropped. `cache` is untyped
    here (LocalResponseCache or LakebaseResponseCache, same get/put/
    invalidate_by_artifact shape)."""
    affected = cascade_reprocess(changed_artifact_id, graph, max_depth=max_depth)
    log_cascade(audit, changed_artifact_id, affected)

    invalidated_counts = {}
    for artifact_id in {changed_artifact_id} | affected:
        count = cache.invalidate_by_artifact(artifact_id)
        if count:
            invalidated_counts[artifact_id] = count

    if invalidated_counts:
        audit.append(
            {
                "event": "response_cache_invalidation",
                "triggered_by": changed_artifact_id,
                "entries_invalidated_by_artifact": invalidated_counts,
            }
        )
    return {"affected_artifacts": affected, "cache_entries_invalidated": invalidated_counts}


def demo() -> None:
    import tempfile
    from pathlib import Path

    from kb.ingestion import CodeConnector, ConfluenceConnector, JiraConnector
    from kb.understanding import build_relationship_graph, chunk_document, classify_document, extract_entities

    all_artifacts = JiraConnector().fetch_since() + ConfluenceConnector().fetch_since() + CodeConnector().fetch_since()
    entities_by_artifact = {}
    for artifact in all_artifacts:
        doc_type = classify_document(artifact)
        entities = set()
        for chunk in chunk_document(artifact, doc_type):
            entities |= extract_entities(chunk)
        entities_by_artifact[artifact.artifact_id] = entities

    graph = build_relationship_graph(entities_by_artifact)

    login_issue_id = next(a.artifact_id for a in all_artifacts if "PROJ-101" in a.artifact_id)
    invoice_issue_id = next(a.artifact_id for a in all_artifacts if "PROJ-104" in a.artifact_id)

    affected = cascade_reprocess(login_issue_id, graph)
    assert affected  # the login ticket shares "Authentication Service" with something
    assert invoice_issue_id not in affected  # unrelated ticket, no shared entities

    with tempfile.TemporaryDirectory() as tmp:
        audit = HashChainLogger(Path(tmp) / "audit.jsonl")
        log_cascade(audit, login_issue_id, affected)
        audit.verify()

    unrelated_id = "nonexistent-artifact"
    assert cascade_reprocess(unrelated_id, graph) == set()

    from kb.response_cache import LocalResponseCache

    cache = LocalResponseCache()
    auth_page_id = next(a.artifact_id for a in all_artifacts if "5501" in a.artifact_id)
    cache.put("k1", "How does auth work?", "Uses JWTs.", [auth_page_id], "model-v1")
    with tempfile.TemporaryDirectory() as tmp:
        audit = HashChainLogger(Path(tmp) / "audit2.jsonl")
        result = cascade_and_invalidate_cache(login_issue_id, graph, cache, audit)
        assert result["cache_entries_invalidated"] == {auth_page_id: 1}
        assert cache.get("k1") is None  # invalidated because the cascade reached the page that fed it
        audit.verify()
    print("dependency_cascade demo OK", affected)


if __name__ == "__main__":
    demo()
