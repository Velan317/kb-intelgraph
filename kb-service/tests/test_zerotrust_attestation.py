import pytest

from kb.zerotrust.attestation import AttestationError, JoinTokenRegistry
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_svid_with_attestation, verify_svid


def test_valid_token_attests_to_the_minted_identity():
    registry = JoinTokenRegistry()
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    token = registry.mint(spiffe_id)

    assert registry.attest(token).as_uri() == spiffe_id.as_uri()


def test_token_is_single_use():
    registry = JoinTokenRegistry()
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    token = registry.mint(spiffe_id)

    registry.attest(token)
    with pytest.raises(AttestationError, match="already used"):
        registry.attest(token)


def test_unknown_token_is_rejected():
    registry = JoinTokenRegistry()
    with pytest.raises(AttestationError, match="unknown"):
        registry.attest("not-a-real-token")


def test_expired_token_is_rejected():
    registry = JoinTokenRegistry()
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    token = registry.mint(spiffe_id, ttl_seconds=-1)
    with pytest.raises(AttestationError, match="expired"):
        registry.attest(token)


def test_issue_svid_with_attestation_produces_a_verifiable_svid():
    ca_cert, ca_key = generate_trust_bundle("kb.vkatos.internal")
    registry = JoinTokenRegistry()
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    token = registry.mint(spiffe_id)

    cert, _key = issue_svid_with_attestation(token, registry, ca_cert, ca_key)
    verified = verify_svid(cert, [ca_cert])
    assert verified.as_uri() == spiffe_id.as_uri()


def test_issue_svid_with_attestation_rejects_reused_token():
    ca_cert, ca_key = generate_trust_bundle("kb.vkatos.internal")
    registry = JoinTokenRegistry()
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    token = registry.mint(spiffe_id)

    issue_svid_with_attestation(token, registry, ca_cert, ca_key)
    with pytest.raises(AttestationError):
        issue_svid_with_attestation(token, registry, ca_cert, ca_key)
