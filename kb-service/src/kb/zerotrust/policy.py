"""Policy Engine (NIST SP 800-207's PE) — the actual access decision,
kept separate from enforcement (gateway.py) so the rule set can change
without touching the enforcement plumbing.

Default-deny: an identity not explicitly listed gets DENY, not a fallback
allow — the core zero-trust posture is "never trust implicitly," so an
unrecognized SPIFFE ID is refused even if its certificate is perfectly
valid (authenticated is not the same as authorized).

Policy is data (JSON), not code — previously a hardcoded Python set,
meaning any change needed a code deploy. Now stored at POLICY_PATH
(default `data/zerotrust_policy.json`, override via KB_POLICY_PATH),
auto-reloaded whenever the file's mtime changes so an operator can edit it
without a process restart. First import materializes the file with the
same default rules this module used to hardcode, so behavior is unchanged
until someone actually edits it.
"""
from __future__ import annotations

import json
import os
from enum import Enum
from pathlib import Path

from kb.zerotrust.spiffe_id import SpiffeId

POLICY_PATH = Path(os.environ.get("KB_POLICY_PATH", Path(__file__).parent.parent.parent.parent / "data" / "zerotrust_policy.json"))

_DEFAULT_ALLOWLIST = [
    {"spiffe_id": "spiffe://kb.vkatos.internal/agent/requirement-agent", "resource": "kb.retrieval", "action": "retrieve"},
    {"spiffe_id": "spiffe://kb.vkatos.internal/pipeline/ingestion", "resource": "kb.bronze", "action": "write"},
]


class PolicyDecision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"


class PolicyStore:
    def __init__(self, path: Path):
        self._path = path
        self._mtime: float | None = None
        self._allowlist: set[tuple[str, str, str]] = set()
        if not self._path.exists():
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(_DEFAULT_ALLOWLIST, indent=2))
        self.reload()

    def reload(self) -> None:
        entries = json.loads(self._path.read_text())
        self._allowlist = {(e["spiffe_id"], e["resource"], e["action"]) for e in entries}
        self._mtime = self._path.stat().st_mtime

    def _refresh_if_changed(self) -> None:
        if self._path.stat().st_mtime != self._mtime:
            self.reload()

    def evaluate(self, spiffe_id: SpiffeId, resource: str, action: str) -> PolicyDecision:
        self._refresh_if_changed()
        key = (spiffe_id.as_uri(), resource, action)
        return PolicyDecision.ALLOW if key in self._allowlist else PolicyDecision.DENY


_default_store = PolicyStore(POLICY_PATH)


def evaluate(spiffe_id: SpiffeId, resource: str, action: str) -> PolicyDecision:
    return _default_store.evaluate(spiffe_id, resource, action)


def reload() -> None:
    _default_store.reload()
