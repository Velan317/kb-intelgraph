"""People who may use the central server: one token each, with what they can see and do.

users.json holds {sha256(token): {"name", "allow": [acl prefixes] (empty = everything), "roles"}}.
Tokens are shown once at creation and stored only as hashes.
Roles: read (default), review (record verdicts on inferred links), approve (approve drafts for
write-back), admin (trigger syncs, upload traces, manage the server).
"""
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

ROLES = ("read", "review", "approve", "admin")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Users:
    def __init__(self, path: str | Path | None, shared_token: str = ""):
        self.path = Path(path) if path else None
        self.shared = shared_token  # INTELGRAPH_TOKEN: one admin token for single-person setups
        self._data: dict = {}
        self._mtime = None

    def _load(self) -> dict:
        if self.path and self.path.is_file():
            m = self.path.stat().st_mtime
            if m != self._mtime:
                self._data, self._mtime = json.loads(self.path.read_text()), m
        return self._data

    def enabled(self) -> bool:
        return bool(self.shared or self._load())

    def check(self, token: str) -> dict | None:
        """The user for a token, or None. Constant-time on the shared token; hashed lookup otherwise."""
        if not token:
            return None
        if self.shared and hmac.compare_digest(token.encode(), self.shared.encode()):
            return {"name": "admin", "allow": [], "roles": list(ROLES)}
        u = self._load().get(_hash(token))
        return dict(u) if u else None

    def add(self, name: str, allow: list[str], roles: list[str]) -> str:
        if not self.path:
            raise ValueError("no users file configured")
        bad = [r for r in roles if r not in ROLES]
        if bad:
            raise ValueError(f"unknown roles {bad}; choose from {ROLES}")
        data = dict(self._load())
        if any(u["name"] == name for u in data.values()):
            raise ValueError(f"user {name!r} exists; remove them first to issue a new token")
        token = secrets.token_urlsafe(32)
        data[_hash(token)] = {"name": name, "allow": allow, "roles": sorted(set(roles) | {"read"})}
        self._write(data)
        return token

    def remove(self, name: str) -> bool:
        data = {h: u for h, u in self._load().items() if u["name"] != name}
        changed = len(data) != len(self._load())
        if changed:
            self._write(data)
        return changed

    def list(self) -> list[dict]:
        return sorted(self._load().values(), key=lambda u: u["name"])

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        self._data, self._mtime = data, self.path.stat().st_mtime
