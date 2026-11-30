"""Wires M1 (Ingestion) -> M2 (Security Validation) -> M3 (Bronze) together.

One release-gated batch run: pull artifacts from every source, scan each,
route by verdict. Nothing here is new logic — this only orchestrates the
three modules that already have their own tests.
"""
from __future__ import annotations

from datetime import datetime

from kb.audit_log import HashChainLogger
from kb.bronze_storage import BronzeStore, ReviewQueue
from kb.ingestion import (
    CodeConnector,
    ConfluenceConnector,
    JiraConnector,
    ReleaseEvent,
    ReleaseGatedTrigger,
    run_batch_ingestion,
)
from kb.security_validation import ScanResult, Verdict, validate_artifact


def run_ingestion_and_storage(
    release_event: ReleaseEvent,
    trigger: ReleaseGatedTrigger,
    jira: JiraConnector,
    confluence: ConfluenceConnector,
    audit: HashChainLogger,
    bronze: BronzeStore,
    review_queue: ReviewQueue,
    code: CodeConnector | None = None,
    since: datetime | None = None,
) -> list[ScanResult]:
    artifacts = run_batch_ingestion(release_event, trigger, jira, confluence, code, since)
    results: list[ScanResult] = []
    for artifact in artifacts:
        result = validate_artifact(artifact, audit)
        if result.verdict == Verdict.CLEARED:
            bronze.append(artifact, result)
        else:
            review_queue.append(artifact, result)
        results.append(result)
    return results


def demo() -> None:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        release = ReleaseEvent(release_id="2026.08.28-1", released_at="2026-08-28T00:00:00Z")
        results = run_ingestion_and_storage(
            release_event=release,
            trigger=ReleaseGatedTrigger(tmp_path / "last_release.txt"),
            jira=JiraConnector(),
            confluence=ConfluenceConnector(),
            audit=HashChainLogger(tmp_path / "audit.jsonl"),
            bronze=BronzeStore(tmp_path / "bronze.jsonl"),
            review_queue=ReviewQueue(tmp_path / "review_queue.jsonl"),
            code=CodeConnector(),
        )
        assert len(results) == 9  # 3 Jira + 3 Confluence + 3 code sample fixtures, all clean
        assert all(r.verdict.value == "cleared" for r in results)
    print("pipeline demo OK")


if __name__ == "__main__":
    demo()
