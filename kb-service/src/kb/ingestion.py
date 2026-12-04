"""M1 — Ingestion: Sources & Triggers.

Fixture-based for now (no Jira/Confluence credentials confirmed yet) — same
output contract (`IngestionArtifact`) a real API-backed connector would
produce, so swapping the fixture read for an `httpx` call later doesn't
change anything downstream. Content is synthetic/public sample data only,
per the data-residency constraint.

Trigger: BR-002/FR-011 release-gated batch — the sole active trigger for
Instance 1 ("refreshed only after release," not continuous polling).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

from kb.security_validation import IngestionArtifact

FIXTURES_DIR = Path(__file__).parent / "fixtures"


class ReleaseEvent(BaseModel):
    release_id: str
    released_at: str


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class JiraConnector:
    """Reads issues from a fixture file shaped like a Jira search response."""

    def __init__(self, fixture_path: Path = FIXTURES_DIR / "sample_jira_issues.json"):
        self.fixture_path = fixture_path

    def fetch_since(self, since: datetime | None = None) -> list[IngestionArtifact]:
        issues = json.loads(self.fixture_path.read_text())
        artifacts = []
        for issue in issues:
            if since is not None and _parse_ts(issue["updated"]) <= since:
                continue
            body = "\n\n".join(
                [issue["summary"], issue["description"], *issue.get("comments", [])]
            )
            artifacts.append(
                IngestionArtifact(
                    artifact_id=f"jira-{issue['key']}",
                    filename=f"{issue['key']}.txt",
                    source="jira",
                    content=body.encode("utf-8"),
                    declared_content_type="text/plain",
                )
            )
        return artifacts


class ConfluenceConnector:
    """Reads pages from a fixture file shaped like a Confluence search response."""

    def __init__(self, fixture_path: Path = FIXTURES_DIR / "sample_confluence_pages.json"):
        self.fixture_path = fixture_path

    def fetch_since(self, since: datetime | None = None) -> list[IngestionArtifact]:
        pages = json.loads(self.fixture_path.read_text())
        artifacts = []
        for page in pages:
            if since is not None and _parse_ts(page["updated"]) <= since:
                continue
            body = f"{page['title']}\n\n{page['body']}"
            artifacts.append(
                IngestionArtifact(
                    artifact_id=f"confluence-{page['id']}",
                    filename=f"{page['id']}.txt",
                    source="confluence",
                    content=body.encode("utf-8"),
                    declared_content_type="text/plain",
                )
            )
        return artifacts


_CODE_CONTENT_TYPES = {
    ".java": "text/x-java-source",
    ".sql": "application/sql",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
}


class CodeConnector:
    """Reads a Git-repo stand-in: local fixture files, one artifact per file.

    Restricted-scope content for M5's BM25 index (Java/SQL/YAML only) —
    no live Git host confirmed yet, so this reads a local fixture directory
    with the same one-artifact-per-file shape a real Git connector would.
    """

    def __init__(self, fixture_dir: Path = FIXTURES_DIR / "sample_code"):
        self.fixture_dir = fixture_dir

    def fetch_since(self, since: datetime | None = None) -> list[IngestionArtifact]:
        artifacts = []
        for path in sorted(self.fixture_dir.iterdir()):
            if since is not None and datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) <= since:
                continue
            content_type = _CODE_CONTENT_TYPES.get(path.suffix, "text/plain")
            artifacts.append(
                IngestionArtifact(
                    artifact_id=f"git-{path.name}",
                    filename=path.name,
                    source="git",
                    content=path.read_bytes(),
                    declared_content_type=content_type,
                )
            )
        return artifacts


class ReleaseGatedTrigger:
    """Fires ingestion once per distinct release_id, never on a bare schedule.

    Tracks the last-processed release_id in a small marker file so a re-run
    against the same release is a no-op rather than a duplicate ingest.
    """

    def __init__(self, marker_path: Path):
        self.marker_path = marker_path
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)

    def _last_release_id(self) -> str | None:
        if not self.marker_path.exists():
            return None
        return self.marker_path.read_text().strip() or None

    def should_run(self, release_event: ReleaseEvent) -> bool:
        return release_event.release_id != self._last_release_id()

    def mark_processed(self, release_event: ReleaseEvent) -> None:
        self.marker_path.write_text(release_event.release_id)


def run_batch_ingestion(
    release_event: ReleaseEvent,
    trigger: ReleaseGatedTrigger,
    jira: JiraConnector,
    confluence: ConfluenceConnector,
    code: CodeConnector | None = None,
    since: datetime | None = None,
) -> list[IngestionArtifact]:
    """M1's single entry point: gate on the release, then pull from every source."""
    if not trigger.should_run(release_event):
        return []
    artifacts = jira.fetch_since(since) + confluence.fetch_since(since)
    if code is not None:
        artifacts += code.fetch_since(since)
    trigger.mark_processed(release_event)
    return artifacts


def demo() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        trigger = ReleaseGatedTrigger(Path(tmp) / "last_release.txt")
        release = ReleaseEvent(release_id="2026.08.28-1", released_at=datetime.now(timezone.utc).isoformat())

        assert trigger.should_run(release) is True
        artifacts = run_batch_ingestion(release, trigger, JiraConnector(), ConfluenceConnector(), CodeConnector())
        assert len(artifacts) == 9  # 3 Jira + 3 Confluence + 3 code fixtures
        assert {a.source for a in artifacts} == {"jira", "confluence", "git"}

        # same release again -> gated off, no duplicate ingest
        assert trigger.should_run(release) is False
        assert run_batch_ingestion(release, trigger, JiraConnector(), ConfluenceConnector(), CodeConnector()) == []

        # a new release -> fires again
        next_release = ReleaseEvent(release_id="2026.08.29-1", released_at=datetime.now(timezone.utc).isoformat())
        assert trigger.should_run(next_release) is True
    print("ingestion demo OK")


if __name__ == "__main__":
    demo()
