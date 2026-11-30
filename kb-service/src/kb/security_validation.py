"""M2 — Security Validation: threat scanning before an artifact reaches Bronze.

Shape: classify -> branch -> always-log (ported from PolicyLens's verified
core, per [[policylens_pattern_adopted]]) — one pure classify function per
check, a priority-ordered verdict decision, a closed outcome enum, and
unconditional audit logging on every path, cleared or not.

Individual checks now live in their own modules (malware_scan.py,
exploit_scan.py, dlp_scan.py, prompt_injection_scan.py) — each grew
substantial enough on its own (real ClamAV integration, recursive archive
scanning, a dozen-plus DLP patterns, decode-and-rescan) to earn that
split; this file re-exports the shared models so every existing importer
(`from kb.security_validation import IngestionArtifact`, etc.) keeps
working unchanged.
"""
from __future__ import annotations

from pathlib import Path

from kb import dlp_scan, exploit_scan, prompt_injection_scan
from kb.malware_scan import EICAR_TEST_SIGNATURE, scan as scan_malware
from kb.security_models import (  # noqa: F401 - re-exported for existing importers
    MAX_ARTIFACT_BYTES,
    IngestionArtifact,
    ScanFinding,
    ScanResult,
    Severity,
    Verdict,
    classify_policy_tag,
)
from kb.audit_log import HashChainLogger

__all__ = [
    "EICAR_TEST_SIGNATURE", "MAX_ARTIFACT_BYTES", "IngestionArtifact", "ScanFinding", "ScanResult",
    "Severity", "Verdict", "classify_policy_tag", "check_structural_schema", "validate_artifact", "demo",
]


def check_structural_schema(artifact: IngestionArtifact) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    if len(artifact.content) == 0:
        findings.append(ScanFinding(check="structural_schema", severity=Severity.CRITICAL, detail="empty artifact"))
        return findings
    if len(artifact.content) > MAX_ARTIFACT_BYTES:
        findings.append(
            ScanFinding(check="structural_schema", severity=Severity.CRITICAL, detail=f"artifact exceeds {MAX_ARTIFACT_BYTES} byte ceiling")
        )
    if artifact.declared_content_type and artifact.declared_content_type.startswith("text/"):
        try:
            artifact.content.decode("utf-8")
        except UnicodeDecodeError:
            findings.append(
                ScanFinding(check="structural_schema", severity=Severity.MEDIUM, detail="declared text/* but not valid utf-8")
            )
    return findings


def _safe_decode(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def validate_artifact(artifact: IngestionArtifact, audit: HashChainLogger) -> ScanResult:
    """Run every check, decide one verdict, log unconditionally."""
    findings: list[ScanFinding] = check_structural_schema(artifact)
    # Empty or oversized is already a rejection; scanning 50 MB+ of content would only cost
    # gigabytes of memory (a cheap denial-of-service) without changing the verdict.
    if not any(f.severity == Severity.CRITICAL for f in findings):
        text = _safe_decode(artifact.content)
        findings.extend(exploit_scan.scan(artifact.content, artifact.declared_content_type))
        findings.extend(scan_malware(artifact.content, artifact.filename))
        findings.extend(dlp_scan.scan(text))
        findings.extend(prompt_injection_scan.scan(text))

    if any(f.severity == Severity.CRITICAL for f in findings):
        verdict = Verdict.REJECTED
    elif any(f.severity == Severity.MEDIUM for f in findings):
        verdict = Verdict.QUARANTINED
    else:
        verdict = Verdict.CLEARED

    result = ScanResult(artifact_id=artifact.artifact_id, verdict=verdict, findings=findings, policy_tag=classify_policy_tag(artifact))

    audit.append(
        {
            "artifact_id": artifact.artifact_id,
            "filename": artifact.filename,
            "source": artifact.source,
            "verdict": verdict.value,
            "findings": [f.model_dump() for f in findings],
        }
    )
    return result


def demo() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        audit = HashChainLogger(Path(tmp) / "m2_audit.jsonl")

        clean = IngestionArtifact(
            artifact_id="a1", filename="notes.txt", source="confluence",
            content=b"How does customer authentication work?", declared_content_type="text/plain",
        )
        assert validate_artifact(clean, audit).verdict == Verdict.CLEARED

        eicar = IngestionArtifact(
            artifact_id="a2", filename="test.txt", source="confluence",
            content=EICAR_TEST_SIGNATURE.encode(), declared_content_type="text/plain",
        )
        assert validate_artifact(eicar, audit).verdict == Verdict.REJECTED

        secret = IngestionArtifact(
            artifact_id="a3", filename="config.txt", source="jira",
            content=b"aws_key=AKIAABCDEFGHIJKLMNOP", declared_content_type="text/plain",
        )
        assert validate_artifact(secret, audit).verdict == Verdict.REJECTED

        audit.verify()  # every one of the three outcomes above was logged
    print("security_validation demo OK")


if __name__ == "__main__":
    demo()
