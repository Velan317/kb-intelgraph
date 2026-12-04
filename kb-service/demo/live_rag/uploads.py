"""Session-only uploaded files for the live KB RAG.

An upload is: intake (true type, macro/encryption/remote-template/zip-bomb
refusal, per-page text) -> M2 on the raw bytes (ClamAV, archive/exploit) AND
on the extracted text (DLP, prompt injection — instructions hidden inside a
document are the main way an upload attacks the LLM) -> chunk per page ->
embed -> held in memory under the caller's session id.

Session-only by design (data-residency safe default): nothing is written to Bronze,
the review queue or disk; the audit chain records only the file's hash, type,
verdicts and counts — never its content. A session expires after
SESSION_TTL_S idle, and the user can remove any file at any time.
"""
from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass, field

from kb.audit_log import HashChainLogger
from kb.file_intake import MIME as _MIME, IntakeRefused, extract
from kb.security_validation import IngestionArtifact, Verdict, validate_artifact
from kb.understanding import Chunk, DocType, chunk_document

SESSION_TTL_S = 60 * 60
MAX_FILES_PER_SESSION = 10
_PLAIN_REASON = {
    "malware_signature": "the antivirus scan matched a known malware signature",
    "exploit_payload": "it contains an executable, a disguised file type or an unsafe archive",
    "sensitive_data": "it appears to contain a secret, credential or card number",
    "prompt_injection": "it contains instructions aimed at the AI (prompt injection)",
    "structural_schema": "the file is empty, too large or not what it claims to be",
}
_SESSION_ID = re.compile(r"^[0-9a-f-]{36}$")


@dataclass
class UploadedFile:
    file_id: str
    name: str
    kind: str
    sha256: str
    pages: int
    chunks: list[tuple[Chunk, int | None]]  # (chunk, page number)
    vectors: list[list[float]]


@dataclass
class Session:
    touched: float = field(default_factory=time.time)
    files: dict[str, UploadedFile] = field(default_factory=dict)


_SESSIONS: dict[str, Session] = {}
_LOCK = threading.Lock()


def valid_session_id(session_id: str | None) -> bool:
    return bool(session_id and _SESSION_ID.match(session_id))


def _purge_expired(audit: HashChainLogger) -> None:
    now = time.time()
    for sid in [s for s, sess in _SESSIONS.items() if now - sess.touched > SESSION_TTL_S]:
        audit.append({"event": "upload_session_expired", "files": len(_SESSIONS[sid].files)})
        del _SESSIONS[sid]


def session_files(session_id: str | None, audit: HashChainLogger) -> list[UploadedFile]:
    with _LOCK:
        _purge_expired(audit)
        sess = _SESSIONS.get(session_id or "")
        if sess is None:
            return []
        sess.touched = time.time()
        return list(sess.files.values())


def remove(session_id: str, file_id: str | None, audit: HashChainLogger) -> int:
    """Removes one file, or the whole session when file_id is None."""
    with _LOCK:
        sess = _SESSIONS.get(session_id)
        if sess is None:
            return 0
        if file_id is None:
            removed = len(sess.files)
            del _SESSIONS[session_id]
        else:
            removed = 1 if sess.files.pop(file_id, None) else 0
    audit.append({"event": "upload_removed", "files": removed})
    return removed


def ingest(session_id: str, name: str, data: bytes, audit: HashChainLogger, embed_fn) -> dict:
    """Returns a status dict for the UI; raises IntakeRefused with a user-safe reason."""
    with _LOCK:
        _purge_expired(audit)
        if len(_SESSIONS.get(session_id, Session()).files) >= MAX_FILES_PER_SESSION:
            raise IntakeRefused(f"a session holds at most {MAX_FILES_PER_SESSION} files; remove one first")
    try:
        extracted = extract(name, data)
    except IntakeRefused as exc:
        audit.append({"event": "upload_refused", "stage": "intake", "reason": str(exc), "bytes": len(data)})
        raise

    file_id = uuid.uuid4().hex[:12]
    base = f"upload-{file_id}"
    verdicts = []
    raw_type = _MIME[extracted.kind]  # intake already confirmed the real type from the bytes
    for suffix, content, ctype in (("raw", data, raw_type), ("text", extracted.text.encode(), "text/plain")):
        artifact = IngestionArtifact(artifact_id=f"{base}-{suffix}", filename=extracted.name, source="upload",
                                     content=content, declared_content_type=ctype)
        result = validate_artifact(artifact, audit)  # full finding detail goes to the audit chain here
        verdicts.append({"scan": suffix, "verdict": result.verdict.value, "checks": sorted({f.check for f in result.findings})})
    if any(v["verdict"] != Verdict.CLEARED.value for v in verdicts):
        # The user sees a plain, de-duplicated reason per check — never the matched pattern,
        # which would be unreadable and would tell an attacker exactly what to rephrase.
        checks = sorted({c for v in verdicts for c in v["checks"]})
        reasons = "; ".join(_PLAIN_REASON.get(c, c) for c in checks) or "flagged by security scan"
        audit.append({"event": "upload_refused", "stage": "scan", "sha256": extracted.sha256, "kind": extracted.kind})
        raise IntakeRefused(f"the file failed the security scan: {reasons}")

    chunks: list[tuple[Chunk, int | None]] = []
    for page in extracted.pages:
        page_id = f"{base}-p{page.number}" if page.number else base
        page_artifact = IngestionArtifact(artifact_id=page_id, filename=extracted.name, source="upload",
                                          content=page.text.encode(), declared_content_type="text/plain")
        chunks += [(c, page.number) for c in chunk_document(page_artifact, DocType.UNKNOWN)]
    vectors = embed_fn([c.text for c, _ in chunks])
    uploaded = UploadedFile(file_id, extracted.name, extracted.kind, extracted.sha256, len(extracted.pages), chunks, vectors)
    with _LOCK:
        _SESSIONS.setdefault(session_id, Session()).files[file_id] = uploaded
    audit.append({"event": "upload_indexed", "sha256": extracted.sha256, "kind": extracted.kind,
                  "pages": uploaded.pages, "chunks": len(chunks)})
    return {"file_id": file_id, "name": uploaded.name, "kind": uploaded.kind, "pages": uploaded.pages,
            "chunks": len(chunks), "scans": verdicts}
