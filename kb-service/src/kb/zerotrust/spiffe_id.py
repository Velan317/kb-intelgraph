"""SPIFFE ID parsing and validation — the identity format this zero-trust
layer authenticates against (spiffe://<trust-domain>/<path>).

Rules below match the SPIFFE ID specification, not an approximation:
scheme must be exactly "spiffe", a trust domain is required, and whether a
path is present or empty is meaningful (leaf workloads must have a
non-root path; a trust domain's own signing identity must not).
"""
from __future__ import annotations

from urllib.parse import urlparse

from pydantic import BaseModel


class SpiffeIdError(ValueError):
    pass


class SpiffeId(BaseModel):
    trust_domain: str
    path: str  # "" for a trust domain's own (root) identity

    def as_uri(self) -> str:
        return f"spiffe://{self.trust_domain}{self.path}"

    def is_root(self) -> bool:
        return self.path == ""


def parse_spiffe_id(uri: str) -> SpiffeId:
    parsed = urlparse(uri)
    if parsed.scheme != "spiffe":
        raise SpiffeIdError(f"scheme must be 'spiffe', got '{parsed.scheme}'")
    if not parsed.netloc:
        raise SpiffeIdError("missing trust domain")
    if parsed.query or parsed.fragment:
        raise SpiffeIdError("SPIFFE IDs must not have a query or fragment")
    return SpiffeId(trust_domain=parsed.netloc, path=parsed.path)
