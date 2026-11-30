"""Shared models for M2's security-validation checks — split out so
malware_scan.py/exploit_scan.py/dlp_scan.py/prompt_injection_scan.py can
each import these without circularly depending on security_validation.py,
which re-exports everything here for existing callers unchanged.
"""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024  # 50 MB


class Severity(str, Enum):
    NONE = "none"
    MEDIUM = "medium"
    CRITICAL = "critical"


class Verdict(str, Enum):
    CLEARED = "cleared"
    QUARANTINED = "quarantined"
    REJECTED = "rejected"


class ScanFinding(BaseModel):
    check: str
    severity: Severity
    detail: str


class IngestionArtifact(BaseModel):
    artifact_id: str
    filename: str
    source: str = Field(description="e.g. jira, confluence, git")
    content: bytes
    declared_content_type: str | None = None


class ScanResult(BaseModel):
    artifact_id: str
    verdict: Verdict
    findings: list[ScanFinding]
    policy_tag: str


_SOURCE_TAGS = {"jira": "issue-tracker", "confluence": "documentation", "git": "source-code"}


def classify_policy_tag(artifact: IngestionArtifact) -> str:
    return _SOURCE_TAGS.get(artifact.source.lower(), "unclassified")
