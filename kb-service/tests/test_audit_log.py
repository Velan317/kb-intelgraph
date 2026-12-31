import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from kb.audit_log import ChainIntegrityError, HashChainLogger


def test_basic_append_and_verify(tmp_path):
    log = HashChainLogger(tmp_path / "audit.jsonl")
    log.append({"a": 1})
    log.append({"b": 2})
    log.verify()  # must not raise


def test_single_entry_tamper_is_detected(tmp_path):
    log = HashChainLogger(tmp_path / "audit.jsonl")
    log.append({"verdict": "cleared"})
    log.append({"verdict": "rejected"})

    lines = log.path.read_text().splitlines()
    tampered = json.loads(lines[0])
    tampered["event"]["verdict"] = "rejected"  # edit one past entry, don't recompute anything downstream
    lines[0] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    log.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(ChainIntegrityError):
        log.verify()


def test_unsigned_log_cannot_detect_a_full_consistent_rewrite(tmp_path):
    """The gap signing closes: hash-chaining alone only protects against
    editing ONE past entry without recomputing what follows. An attacker
    with equivalent write access can rebuild the whole file from scratch,
    recomputing every hash correctly — verify() sees a perfectly valid
    chain, just a false one."""
    log = HashChainLogger(tmp_path / "audit.jsonl")
    log.append({"verdict": "rejected", "reason": "malware"})

    forged = HashChainLogger(tmp_path / "forged.jsonl")
    forged.append({"verdict": "cleared"})  # a different, self-consistent history

    forged.verify()  # passes — it's internally consistent, just not the truth
    assert forged.path.read_text() != log.path.read_text()


def test_signed_log_detects_a_full_rewrite_without_the_notary_key(tmp_path):
    notary_key = Ed25519PrivateKey.generate()
    signed_log = HashChainLogger(tmp_path / "audit.jsonl", notary_key=notary_key)
    signed_log.append({"verdict": "rejected", "reason": "malware"})
    signed_log.verify()  # passes with the real notary key available

    # attacker rebuilds a false but internally-consistent chain, WITHOUT the notary key
    forger_key = Ed25519PrivateKey.generate()
    forged = HashChainLogger(tmp_path / "audit.jsonl", notary_key=forger_key)
    forged.path.unlink()
    forged.path.touch()
    forged.append({"verdict": "cleared"})  # forged history, signed with the WRONG key

    # a verifier holding the REAL notary's public key catches the forgery
    verifier = HashChainLogger(tmp_path / "audit.jsonl", notary_public_key=notary_key.public_key())
    with pytest.raises(ChainIntegrityError, match="signature"):
        verifier.verify()


def test_verify_without_notary_key_configured_ignores_signatures(tmp_path):
    """A caller that never asked for signature verification (no
    notary_public_key given) still gets ordinary hash-chain checking —
    signing is additive, not a breaking change to existing callers."""
    notary_key = Ed25519PrivateKey.generate()
    log = HashChainLogger(tmp_path / "audit.jsonl", notary_key=notary_key)
    log.append({"a": 1})

    plain_reader = HashChainLogger(tmp_path / "audit.jsonl")
    plain_reader.verify()  # no notary_public_key supplied -> signature not checked, hash chain still is


def test_missing_signature_is_rejected_when_notary_key_expected(tmp_path):
    log = HashChainLogger(tmp_path / "audit.jsonl")  # unsigned
    log.append({"a": 1})

    notary_key = Ed25519PrivateKey.generate()
    verifier = HashChainLogger(tmp_path / "audit.jsonl", notary_public_key=notary_key.public_key())
    with pytest.raises(ChainIntegrityError, match="expected a notary signature"):
        verifier.verify()


def test_concurrent_writers_never_fork_the_chain(tmp_path):
    # regression: two writers read the same prev_hash and forked the chain
    # (found live: evaluation run + server sharing one log)
    import subprocess
    import sys
    import threading

    log = tmp_path / "shared.jsonl"
    writer = (
        "import sys; sys.path.insert(0, 'src'); from pathlib import Path; from kb.audit_log import HashChainLogger; "
        f"lg = HashChainLogger(Path({str(log)!r})); [lg.append({{'p': i}}) for i in range(40)]"
    )
    procs = [subprocess.Popen([sys.executable, "-c", writer]) for _ in range(3)]
    logger = HashChainLogger(log)
    threads = [threading.Thread(target=lambda: [logger.append({"t": i}) for i in range(40)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(p.wait() == 0 for p in procs)
    logger.verify()
    assert sum(1 for _ in log.open()) == 3 * 40 + 4 * 40


def test_append_reads_only_the_tail_and_notices_a_cut_end(tmp_path, monkeypatch):
    from kb import audit_log
    log = audit_log.HashChainLogger(tmp_path / "a.jsonl")
    for i in range(50):
        log.append({"i": i})
    reads = []
    real = audit_log._last_line
    monkeypatch.setattr(audit_log, "_last_line", lambda f: reads.append(1) or real(f))
    log.append({"i": 50})
    assert reads == []  # the last hash and sequence are kept in memory: no re-read per write
    other = audit_log.HashChainLogger(tmp_path / "a.jsonl")  # a second writer on the same file
    other.append({"i": 51})
    log.append({"i": 52})  # the file changed under it: it reads the tail once, the chain stays one chain
    log.verify()
    assert [json.loads(x)["seq"] for x in (tmp_path / "a.jsonl").read_text().splitlines()][-3:] == [50, 51, 52]
    lines = (tmp_path / "a.jsonl").read_text().splitlines()
    (tmp_path / "a.jsonl").write_text("\n".join(lines[:-5]) + "\n")
    assert not log.truncated()
    log.append({"i": 53})
    assert log.truncated()
