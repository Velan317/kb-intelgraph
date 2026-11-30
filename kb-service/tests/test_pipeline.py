from pathlib import Path

from kb.audit_log import HashChainLogger
from kb.bronze_storage import BronzeStore, ReviewQueue
from kb.ingestion import ConfluenceConnector, JiraConnector, ReleaseEvent, ReleaseGatedTrigger
from kb.pipeline import run_ingestion_and_storage


def test_full_batch_all_clean_fixtures_reach_bronze(tmp_path: Path):
    release = ReleaseEvent(release_id="r1", released_at="2026-08-28T00:00:00Z")
    bronze = BronzeStore(tmp_path / "bronze.jsonl")
    results = run_ingestion_and_storage(
        release_event=release,
        trigger=ReleaseGatedTrigger(tmp_path / "marker.txt"),
        jira=JiraConnector(),
        confluence=ConfluenceConnector(),
        audit=HashChainLogger(tmp_path / "audit.jsonl"),
        bronze=bronze,
        review_queue=ReviewQueue(tmp_path / "review.jsonl"),
    )
    assert len(results) == 6
    assert len(bronze.read_all()) == 6


def test_second_run_same_release_is_a_noop(tmp_path: Path):
    release = ReleaseEvent(release_id="r1", released_at="2026-08-28T00:00:00Z")
    trigger = ReleaseGatedTrigger(tmp_path / "marker.txt")
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    bronze = BronzeStore(tmp_path / "bronze.jsonl")
    review_queue = ReviewQueue(tmp_path / "review.jsonl")

    run_ingestion_and_storage(release, trigger, JiraConnector(), ConfluenceConnector(), audit, bronze, review_queue)
    second = run_ingestion_and_storage(
        release, trigger, JiraConnector(), ConfluenceConnector(), audit, bronze, review_queue
    )
    assert second == []
    assert len(bronze.read_all()) == 6  # unchanged, not duplicated
