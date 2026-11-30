"""Hash-chained, append-only audit log.

Shared by every KB module (M2 security validation now; M9 change capture,
versioning, and the feedback loop later) — one logger, one file format, per
the engagement's existing audit-log pattern (ported from vkatos_agentos).

Optional notary signing: pass `notary_key` (an Ed25519 private key) at
construction and every entry also gets a signature over its entry_hash,
checked by `verify()` against `notary_public_key`. This is the difference
between "tamper-evident" and "external-anchor-resistant": hash-chaining
alone only catches editing ONE past entry — an attacker with equivalent
write access could still rewrite the entire file end-to-end, recomputing
every hash consistently, and `verify()` would see nothing wrong. Without
the notary private key (which should live somewhere other than beside this
file — Secret Scope in production, not this directory), they cannot also
produce valid signatures for their forged entries. Without a notary key
supplied, this behaves exactly as before — fully backward compatible.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

GENESIS_HASH = "0" * 64


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    timestamp: str
    event: dict[str, Any]
    prev_hash: str
    entry_hash: str


class ChainIntegrityError(Exception):
    """Raised when a stored entry's hash doesn't match its recomputed hash."""


class HashChainLogger:
    """Append-only JSONL audit log where each line commits to the previous one.

    Tampering with or deleting a past line breaks every subsequent hash,
    which `verify()` detects.
    """

    def __init__(
        self, path: Path, notary_key: Ed25519PrivateKey | None = None, notary_public_key: Ed25519PublicKey | None = None
    ):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
        self._notary_key = notary_key
        self._notary_public_key = notary_public_key or (notary_key.public_key() if notary_key else None)

    def append(self, event: dict[str, Any]) -> AuditEntry:
        """Log one event unconditionally — called on every ingestion outcome,
        cleared or rejected alike, never gated on the verdict.

        Read-last-hash and write happen under one exclusive lock on the log
        file: without it, two writers (threads of a threaded server, or two
        processes sharing the log) read the same prev_hash and fork the chain
        — found live when an evaluation run and the server wrote concurrently.
        flock is per open-file, so it serialises threads and processes alike."""
        with self.path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                lines = [line for line in f if line.strip()]
                prev_hash = json.loads(lines[-1])["entry_hash"] if lines else GENESIS_HASH
                seq = len(lines)
                timestamp = datetime.now(timezone.utc).isoformat()
                body = {"seq": seq, "timestamp": timestamp, "event": event, "prev_hash": prev_hash}
                entry_hash = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
                record = {**body, "entry_hash": entry_hash}
                if self._notary_key is not None:
                    record["signature"] = self._notary_key.sign(entry_hash.encode("utf-8")).hex()
                f.seek(0, 2)
                f.write(_canonical(record) + "\n")
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return AuditEntry(seq=seq, timestamp=timestamp, event=event, prev_hash=prev_hash, entry_hash=entry_hash)

    def verify(self) -> None:
        """Walk the chain and raise ChainIntegrityError at the first break."""
        prev_hash = GENESIS_HASH
        with self.path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f):
                if not line.strip():
                    continue
                record = json.loads(line)
                stored_hash = record["entry_hash"]
                body = {k: record[k] for k in ("seq", "timestamp", "event", "prev_hash")}
                recomputed = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
                if recomputed != stored_hash:
                    raise ChainIntegrityError(f"line {lineno}: hash mismatch, log tampered or corrupted")
                if record["prev_hash"] != prev_hash:
                    raise ChainIntegrityError(f"line {lineno}: prev_hash does not match preceding entry")

                signature = record.get("signature")
                if self._notary_public_key is not None:
                    if signature is None:
                        raise ChainIntegrityError(f"line {lineno}: expected a notary signature, entry has none")
                    try:
                        self._notary_public_key.verify(bytes.fromhex(signature), stored_hash.encode("utf-8"))
                    except InvalidSignature as exc:
                        raise ChainIntegrityError(f"line {lineno}: notary signature verification failed") from exc

                prev_hash = stored_hash


def demo() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        log = HashChainLogger(Path(tmp) / "audit.jsonl")
        log.append({"artifact_id": "a1", "verdict": "CLEARED"})
        log.append({"artifact_id": "a2", "verdict": "REJECTED", "reason": "malware_signature"})
        log.verify()  # must not raise

        # tamper with line 1 and confirm verify() catches it
        lines = log.path.read_text().splitlines()
        tampered = json.loads(lines[0])
        tampered["event"]["verdict"] = "REJECTED"
        lines[0] = _canonical(tampered)
        log.path.write_text("\n".join(lines) + "\n")
        try:
            log.verify()
            raise AssertionError("tampering was not detected")
        except ChainIntegrityError:
            pass
    print("audit_log demo OK")


if __name__ == "__main__":
    demo()
