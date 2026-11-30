"""M3 — Raw Storage: Bronze.

Local JSONL stand-in for a Delta/Unity Catalog table — no Databricks
workspace connection available from this machine yet. Same two entry
points (`append`/`read_all`) a real Delta-backed implementation would
expose, so swapping this for `spark.write.format("delta")` later doesn't
change any caller.

Per the diagram: only CLEARED artifacts reach Bronze. QUARANTINED/REJECTED
artifacts go to the review queue instead — the audit log (M2) already has
the tamper-evident history of every verdict; this queue is the actionable
worklist for a human to clear or discard.

Optional at-rest encryption: pass `encryption_key` (a Fernet key, see
kb.zerotrust.at_rest) to encrypt the `content` field before it touches
disk. Without one, behaves exactly as before — plaintext, backward
compatible.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kb.security_validation import IngestionArtifact, ScanResult
from kb.zerotrust.at_rest import decrypt_text, encrypt_text


def _record(artifact: IngestionArtifact, result: ScanResult, encryption_key: bytes | None) -> dict[str, Any]:
    content = artifact.content.decode("utf-8", errors="replace")
    return {
        "artifact_id": artifact.artifact_id,
        "filename": artifact.filename,
        "source": artifact.source,
        "policy_tag": result.policy_tag,
        "content": encrypt_text(encryption_key, content) if encryption_key else content,
        "content_encrypted": encryption_key is not None,
        "verdict": result.verdict.value,
        "stored_at": datetime.now(timezone.utc).isoformat(),
    }


class _JsonlStore:
    def __init__(self, path: Path, encryption_key: bytes | None = None):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
        self._encryption_key = encryption_key

    def append(self, artifact: IngestionArtifact, result: ScanResult) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_record(artifact, result, self._encryption_key)) + "\n")

    def read_all(self) -> list[dict[str, Any]]:
        records = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    records.append(json.loads(line))
        return records

    def read_all_decrypted(self) -> list[dict[str, Any]]:
        """Like read_all(), but decrypts `content` for records that were
        encrypted — requires this store to hold the same encryption_key
        they were written with."""
        records = self.read_all()
        for record in records:
            if record.get("content_encrypted"):
                if self._encryption_key is None:
                    raise ValueError(f"record {record['artifact_id']} is encrypted but no encryption_key was provided")
                record["content"] = decrypt_text(self._encryption_key, record["content"])
        return records


class BronzeStore(_JsonlStore):
    """Cleared artifacts only."""


class ReviewQueue(_JsonlStore):
    """Quarantined/rejected artifacts awaiting human review."""

    def append(self, artifact: IngestionArtifact, result: ScanResult) -> None:
        record = _record(artifact, result, self._encryption_key)
        record["findings"] = [f.model_dump() for f in result.findings]
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")


def demo() -> None:
    import tempfile

    from kb.audit_log import HashChainLogger
    from kb.security_validation import validate_artifact

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        audit = HashChainLogger(tmp_path / "audit.jsonl")
        bronze = BronzeStore(tmp_path / "bronze.jsonl")
        review_queue = ReviewQueue(tmp_path / "review_queue.jsonl")

        clean = IngestionArtifact(
            artifact_id="b1", filename="notes.txt", source="confluence",
            content=b"Ordinary architecture notes.", declared_content_type="text/plain",
        )
        dirty = IngestionArtifact(
            artifact_id="b2", filename="config.txt", source="jira",
            content=b"aws_key=AKIAABCDEFGHIJKLMNOP", declared_content_type="text/plain",
        )

        for artifact in (clean, dirty):
            result = validate_artifact(artifact, audit)
            if result.verdict.value == "cleared":
                bronze.append(artifact, result)
            else:
                review_queue.append(artifact, result)

        assert len(bronze.read_all()) == 1
        assert len(review_queue.read_all()) == 1
        assert review_queue.read_all()[0]["findings"]
    print("bronze_storage demo OK")


if __name__ == "__main__":
    demo()
