"""At-rest encryption for the local JSONL stores (Bronze, review queue) —
these hold actual artifact content in plaintext today. Fernet (AES-128-CBC
+ HMAC, from the `cryptography` library already a dependency) rather than
hand-rolled crypto.

Production's real answer here is Databricks' native storage-layer
encryption on Delta/Unity Catalog — automatic, not something to reimplement
— so this exists for the local JSONL stand-ins specifically, not as a
claim that hand-built encryption belongs in the eventual production path.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

EncryptionError = InvalidToken


def load_or_generate_fernet_key(path: Path) -> bytes:
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{path} is readable/writable by group or others (mode {oct(mode)}) — refusing to load a key from it")
        return path.read_bytes()

    key = Fernet.generate_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def encrypt_text(key: bytes, text: str) -> str:
    return Fernet(key).encrypt(text.encode("utf-8")).decode("ascii")


def decrypt_text(key: bytes, token: str) -> str:
    return Fernet(key).decrypt(token.encode("ascii")).decode("utf-8")
