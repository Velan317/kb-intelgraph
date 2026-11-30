"""A sealed capability token — minted only by KBGateway after successful
authorization, required by kb.retrieval.retrieve_gated() to actually run a
query. Presenting one is what proves a caller went through the gateway.

# ponytail: honesty about what this does and doesn't buy. Within one
# Python process, nothing stops equally-privileged code from importing
# this module and reading `_MODULE_SECRET` directly to forge a capability
# — Python has no true private construction. What this DOES raise the bar
# against is the actual failure mode that matters here: a casual
# `import kb.retrieval; retrieve(...)` that skips the gateway by mistake,
# or a caller that never thought about authorization at all. The real
# fix — a caller that cannot reach the store at all without the gateway,
# because the store lives behind a network boundary — needs the store to
# be a genuinely separate, network-authenticated resource (a real Vector
# Search endpoint), not a Python object in the same process.
"""
from __future__ import annotations

import secrets

from kb.zerotrust.spiffe_id import SpiffeId

_MODULE_SECRET = secrets.token_bytes(32)


class RetrievalCapability:
    def __init__(self, _secret: bytes, spiffe_id: SpiffeId):
        if _secret != _MODULE_SECRET:
            raise PermissionError("RetrievalCapability cannot be constructed outside kb.zerotrust.gateway")
        self.spiffe_id = spiffe_id


def _mint(spiffe_id: SpiffeId) -> RetrievalCapability:
    """Only callable from within this module's own trust — gateway.py
    calls this after a real authorization decision, never exported for
    general use."""
    return RetrievalCapability(_MODULE_SECRET, spiffe_id)
