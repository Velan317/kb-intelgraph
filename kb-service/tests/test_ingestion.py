from datetime import datetime, timezone
from pathlib import Path

import pytest

from kb.ingestion import (
    ConfluenceConnector,
    JiraConnector,
    ReleaseEvent,
    ReleaseGatedTrigger,
    run_batch_ingestion,
)


def test_jira_connector_reads_fixtures():
    artifacts = JiraConnector().fetch_since()
    assert len(artifacts) == 3
    assert all(a.source == "jira" for a in artifacts)
    assert artifacts[0].artifact_id == "jira-PROJ-101"
    assert b"Customer login fails" in artifacts[0].content


def test_confluence_connector_reads_fixtures():
    artifacts = ConfluenceConnector().fetch_since()
    assert len(artifacts) == 3
    assert all(a.source == "confluence" for a in artifacts)


def test_jira_connector_filters_by_since():
    since = datetime(2026, 8, 23, tzinfo=timezone.utc)
    artifacts = JiraConnector().fetch_since(since)
    assert len(artifacts) == 1
    assert artifacts[0].artifact_id == "jira-PROJ-108"


def test_release_gated_trigger_fires_once_per_release(tmp_path: Path):
    trigger = ReleaseGatedTrigger(tmp_path / "marker.txt")
    release = ReleaseEvent(release_id="r1", released_at="2026-08-28T00:00:00Z")

    assert trigger.should_run(release) is True
    trigger.mark_processed(release)
    assert trigger.should_run(release) is False

    next_release = ReleaseEvent(release_id="r2", released_at="2026-08-29T00:00:00Z")
    assert trigger.should_run(next_release) is True


def test_run_batch_ingestion_gated_on_release(tmp_path: Path):
    trigger = ReleaseGatedTrigger(tmp_path / "marker.txt")
    release = ReleaseEvent(release_id="r1", released_at="2026-08-28T00:00:00Z")

    first = run_batch_ingestion(release, trigger, JiraConnector(), ConfluenceConnector())
    assert len(first) == 6

    second = run_batch_ingestion(release, trigger, JiraConnector(), ConfluenceConnector())
    assert second == []
