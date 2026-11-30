"""Join-token node attestation — the same method real SPIRE supports for
simple/testing deployments (SPIRE's own "join_token" node attestor): an
operator mints a one-time-use, short-lived token out-of-band and hands it
to the new workload; the workload redeems it here to receive an SVID.

This is the piece that was missing before: minting an identity now
requires possessing a token issued by someone who already controls the
trust domain, not just calling issue_leaf_svid() directly with any
SPIFFE ID you like. It does not replace real attestation methods (verifying
a cloud IAM role, a K8s pod identity, a TPM quote) — join-token is
explicitly SPIRE's low-assurance option, real per the spec, not the
strongest one.
"""
from __future__ import annotations

import datetime
import secrets

from kb.zerotrust.spiffe_id import SpiffeId


class AttestationError(Exception):
    pass


class _JoinTokenRecord:
    def __init__(self, spiffe_id: SpiffeId, expires_at: datetime.datetime):
        self.spiffe_id = spiffe_id
        self.expires_at = expires_at
        self.used = False


class JoinTokenRegistry:
    """Stands in for a SPIRE Server's attestation record-keeping."""

    def __init__(self):
        self._tokens: dict[str, _JoinTokenRecord] = {}

    def mint(self, spiffe_id: SpiffeId, ttl_seconds: int = 300) -> str:
        """Operator action, out of band from whatever will attest with the
        result — this is the trust-establishing step."""
        token = secrets.token_urlsafe(32)
        expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ttl_seconds)
        self._tokens[token] = _JoinTokenRecord(spiffe_id, expires_at)
        return token

    def attest(self, token: str) -> SpiffeId:
        """Workload action: redeem the token exactly once for the identity
        it was minted for. Raises on unknown/reused/expired tokens."""
        record = self._tokens.get(token)
        if record is None:
            raise AttestationError("unknown join token")
        if record.used:
            raise AttestationError("join token already used")
        if datetime.datetime.now(datetime.timezone.utc) > record.expires_at:
            raise AttestationError("join token expired")
        record.used = True
        return record.spiffe_id
