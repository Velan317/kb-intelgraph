"""Key persistence — CA and notary Ed25519 private keys were being
regenerated fresh in memory on every process run before this, which meant
no real key custody at all (a "trust root" that doesn't survive a
restart). Loads a key from disk if present, generates and persists one
(mode 0600) if not.

Production's real home for these is Databricks Secret Scope — per this
engagement's own architecture footprint — not a file on a laptop. This is
the local-dev stand-in for that, same pattern as everything else in
`databricks/`: a real interface, a local implementation until the real
target exists.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def load_or_generate_ed25519_key(path: Path) -> Ed25519PrivateKey:
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{path} is readable/writable by group or others (mode {oct(mode)}) — refusing to load a key from it")
        return serialization.load_pem_private_key(path.read_bytes(), password=None)

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return key
