"""X.509-SVID issuance and verification — SPIFFE's workload-identity
certificate format (real spec, verified against github.com/spiffe/spiffe
before writing this): the SPIFFE ID lives in exactly one URI SubjectAltName,
a leaf cert has cA=False and a non-root path, a trust-domain CA cert has no
path and CA:true with keyCertSign/cRLSign set.

# ponytail: `generate_trust_bundle` stands in for a real SPIRE Server's
# root of trust — good enough to test verification logic against real
# X.509 certs, not a claim that this replaces SPIRE. `issue_leaf_svid` is
# the low-level primitive; `issue_svid_with_attestation` (below, backed by
# attestation.py's join-token registry) is the gated path production
# issuance should actually use — auto-rotation still isn't implemented,
# no live SPIRE deployment exists to test that against regardless.
"""
from __future__ import annotations

import datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID

from kb.zerotrust.spiffe_id import SpiffeId, SpiffeIdError, parse_spiffe_id


class SvidVerificationError(Exception):
    pass


class RevocationList:
    """CRL-equivalent: serial numbers revoked before their natural TTL
    expiry. Without this, a compromised SVID stays valid until it times
    out on its own — this lets an operator cut it off immediately."""

    def __init__(self):
        self._revoked: set[int] = set()

    def revoke(self, serial_number: int) -> None:
        self._revoked.add(serial_number)

    def is_revoked(self, serial_number: int) -> bool:
        return serial_number in self._revoked


def _spiffe_uri_sans(cert: x509.Certificate) -> list[str]:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return []
    return [uri for uri in san.value.get_values_for_type(x509.UniformResourceIdentifier) if uri.startswith("spiffe://")]


def generate_trust_bundle(trust_domain: str, ttl_days: int = 3650):
    """A self-signed root CA whose own SPIFFE ID is the bare trust domain
    (no path) — stands in for a real SPIRE Server's trust bundle."""
    key = ed25519.Ed25519PrivateKey.generate()
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, trust_domain)])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=ttl_days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier(f"spiffe://{trust_domain}")]), critical=True
        )
    )
    cert = builder.sign(key, None)  # Ed25519 does not use a separate hash algorithm
    return cert, key


def issue_leaf_svid(spiffe_id: SpiffeId, ca_cert: x509.Certificate, ca_key, ttl_seconds: int = 3600):
    """A short-lived leaf SVID for one workload — real SPIRE Agents rotate
    these automatically; here the caller controls `ttl_seconds` directly."""
    if spiffe_id.is_root():
        raise SpiffeIdError("leaf SVIDs must have a non-root path")
    key = ed25519.Ed25519PrivateKey.generate()
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([]))  # SVIDs typically omit Subject; identity lives in the SAN
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(seconds=ttl_seconds))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(spiffe_id.as_uri())]), critical=True)
    )
    cert = builder.sign(ca_key, None)
    return cert, key


def issue_svid_with_attestation(token: str, registry, ca_cert: x509.Certificate, ca_key, ttl_seconds: int = 3600):
    """The gated issuance path: redeems a join token (minted out-of-band by
    an operator via JoinTokenRegistry.mint) instead of accepting any
    caller-supplied SpiffeId directly. `registry` is untyped here to avoid
    importing attestation.py at module load for callers that don't need it."""
    from kb.zerotrust.attestation import JoinTokenRegistry  # local import, see above

    if not isinstance(registry, JoinTokenRegistry):
        raise TypeError("issue_svid_with_attestation requires a JoinTokenRegistry")
    spiffe_id = registry.attest(token)
    return issue_leaf_svid(spiffe_id, ca_cert, ca_key, ttl_seconds=ttl_seconds)


def verify_svid(
    peer_cert: x509.Certificate, trust_bundle: list[x509.Certificate], revocation_list: RevocationList | None = None
) -> SpiffeId:
    """Full chain-of-trust + spec-conformance check. Raises
    SvidVerificationError on any failure, naming the specific reason."""
    if revocation_list is not None and revocation_list.is_revoked(peer_cert.serial_number):
        raise SvidVerificationError("SVID has been revoked")

    now = datetime.datetime.now(datetime.timezone.utc)
    not_before = peer_cert.not_valid_before_utc
    not_after = peer_cert.not_valid_after_utc
    if now < not_before or now > not_after:
        raise SvidVerificationError("SVID is expired or not yet valid")

    issuer_cert = next((ca for ca in trust_bundle if ca.subject == peer_cert.issuer), None)
    if issuer_cert is None:
        raise SvidVerificationError("SVID issuer is not in the trust bundle")
    try:
        issuer_cert.public_key().verify(peer_cert.signature, peer_cert.tbs_certificate_bytes)
    except Exception as exc:
        raise SvidVerificationError(f"signature verification failed: {exc}") from exc

    basic_constraints = peer_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    if basic_constraints.ca:
        raise SvidVerificationError("leaf SVID must not have cA=true")

    key_usage = peer_cert.extensions.get_extension_for_class(x509.KeyUsage).value
    if key_usage.key_cert_sign or key_usage.crl_sign:
        raise SvidVerificationError("leaf SVID must not carry keyCertSign or cRLSign")

    uris = _spiffe_uri_sans(peer_cert)
    if len(uris) != 1:
        raise SvidVerificationError(f"expected exactly one SPIFFE URI SAN, found {len(uris)}")

    spiffe_id = parse_spiffe_id(uris[0])
    if spiffe_id.is_root():
        raise SvidVerificationError("leaf SVID's SPIFFE ID must have a non-root path")
    return spiffe_id


def demo() -> None:
    from kb.zerotrust.spiffe_id import parse_spiffe_id

    ca_cert, ca_key = generate_trust_bundle("kb.vkatos.internal")
    agent_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    leaf_cert, _leaf_key = issue_leaf_svid(agent_id, ca_cert, ca_key)

    verified_id = verify_svid(leaf_cert, [ca_cert])
    assert verified_id.as_uri() == agent_id.as_uri()

    other_ca_cert, other_ca_key = generate_trust_bundle("attacker.example")
    forged_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    forged_cert, _ = issue_leaf_svid(forged_id, other_ca_cert, other_ca_key)
    try:
        verify_svid(forged_cert, [ca_cert])
        raise AssertionError("forged SVID from an untrusted CA was accepted")
    except SvidVerificationError:
        pass

    expired_cert, _ = issue_leaf_svid(agent_id, ca_cert, ca_key, ttl_seconds=-10)
    try:
        verify_svid(expired_cert, [ca_cert])
        raise AssertionError("expired SVID was accepted")
    except SvidVerificationError:
        pass
    print("svid demo OK")


if __name__ == "__main__":
    demo()
