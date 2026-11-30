import pytest

from kb.zerotrust.spiffe_id import SpiffeIdError, parse_spiffe_id


def test_parses_trust_domain_and_path():
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    assert spiffe_id.trust_domain == "kb.vkatos.internal"
    assert spiffe_id.path == "/agent/requirement-agent"
    assert spiffe_id.is_root() is False


def test_root_identity_has_empty_path():
    spiffe_id = parse_spiffe_id("spiffe://kb.vkatos.internal")
    assert spiffe_id.path == ""
    assert spiffe_id.is_root() is True


def test_as_uri_round_trips():
    uri = "spiffe://kb.vkatos.internal/agent/requirement-agent"
    assert parse_spiffe_id(uri).as_uri() == uri


def test_rejects_wrong_scheme():
    with pytest.raises(SpiffeIdError):
        parse_spiffe_id("https://kb.vkatos.internal/agent/requirement-agent")


def test_rejects_missing_trust_domain():
    with pytest.raises(SpiffeIdError):
        parse_spiffe_id("spiffe:///agent/requirement-agent")


def test_rejects_query_or_fragment():
    with pytest.raises(SpiffeIdError):
        parse_spiffe_id("spiffe://kb.vkatos.internal/agent?admin=true")
