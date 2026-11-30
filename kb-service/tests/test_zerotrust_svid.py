import datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ed25519

from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import RevocationList, SvidVerificationError, generate_trust_bundle, issue_leaf_svid, verify_svid

TRUST_DOMAIN = "kb.vkatos.internal"


@pytest.fixture
def trust_bundle():
    ca_cert, ca_key = generate_trust_bundle(TRUST_DOMAIN)
    return ca_cert, ca_key


def test_valid_svid_verifies_and_extracts_correct_spiffe_id(trust_bundle):
    ca_cert, ca_key = trust_bundle
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    leaf_cert, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key)

    verified = verify_svid(leaf_cert, [ca_cert])
    assert verified.as_uri() == spiffe_id.as_uri()


def test_expired_svid_is_rejected(trust_bundle):
    ca_cert, ca_key = trust_bundle
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    expired_cert, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key, ttl_seconds=-10)

    with pytest.raises(SvidVerificationError, match="expired"):
        verify_svid(expired_cert, [ca_cert])


def test_svid_from_untrusted_ca_is_rejected(trust_bundle):
    ca_cert, _ca_key = trust_bundle
    other_ca_cert, other_ca_key = generate_trust_bundle("attacker.example")
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    forged_cert, _ = issue_leaf_svid(spiffe_id, other_ca_cert, other_ca_key)

    with pytest.raises(SvidVerificationError, match="trust bundle"):
        verify_svid(forged_cert, [ca_cert])


def test_svid_with_tampered_signature_is_rejected(trust_bundle):
    ca_cert, ca_key = trust_bundle
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    leaf_cert, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key)

    # sign the same cert content with a different key -> same claimed issuer, bad signature
    impostor_key = ed25519.Ed25519PrivateKey.generate()
    now = datetime.datetime.now(datetime.timezone.utc)
    tampered = (
        x509.CertificateBuilder()
        .subject_name(leaf_cert.subject)
        .issuer_name(leaf_cert.issuer)  # claims to be from the real CA
        .public_key(leaf_cert.public_key())
        .serial_number(leaf_cert.serial_number)
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(spiffe_id.as_uri())]), critical=True)
        .sign(impostor_key, None)  # NOT signed by the real ca_key
    )

    with pytest.raises(SvidVerificationError, match="signature verification failed"):
        verify_svid(tampered, [ca_cert])


def test_leaf_svid_cannot_be_issued_for_root_identity(trust_bundle):
    ca_cert, ca_key = trust_bundle
    root_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}")
    with pytest.raises(Exception):
        issue_leaf_svid(root_id, ca_cert, ca_key)


def test_revoked_svid_is_rejected_even_though_still_within_ttl(trust_bundle):
    ca_cert, ca_key = trust_bundle
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    leaf_cert, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key)

    revocation_list = RevocationList()
    assert verify_svid(leaf_cert, [ca_cert], revocation_list).as_uri() == spiffe_id.as_uri()  # not revoked yet

    revocation_list.revoke(leaf_cert.serial_number)
    with pytest.raises(SvidVerificationError, match="revoked"):
        verify_svid(leaf_cert, [ca_cert], revocation_list)


def test_revoking_one_serial_does_not_affect_another(trust_bundle):
    ca_cert, ca_key = trust_bundle
    spiffe_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    cert_a, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key)
    cert_b, _ = issue_leaf_svid(spiffe_id, ca_cert, ca_key)  # different serial, same identity

    revocation_list = RevocationList()
    revocation_list.revoke(cert_a.serial_number)

    with pytest.raises(SvidVerificationError, match="revoked"):
        verify_svid(cert_a, [ca_cert], revocation_list)
    assert verify_svid(cert_b, [ca_cert], revocation_list).as_uri() == spiffe_id.as_uri()
