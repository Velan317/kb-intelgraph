from pathlib import Path

import pytest

from kb.audit_log import HashChainLogger
from kb.embedding_storage import LocalVectorStore, build_payload, embed
from kb.ingestion import CodeConnector
from kb.organization import BM25Index, route_chunks
from kb.understanding import chunk_document, classify_document
from kb.retrieval import retrieve_gated
from kb.zerotrust.capability import RetrievalCapability
from kb.zerotrust.gateway import AccessDenied, KBGateway
from kb.zerotrust.policy import evaluate, PolicyDecision
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import RevocationList, generate_trust_bundle, issue_leaf_svid

TRUST_DOMAIN = "kb.vkatos.internal"


@pytest.fixture
def indexed_store():
    store = LocalVectorStore()
    bm25 = BM25Index()
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    doc_type = classify_document(java)
    chunks = chunk_document(java, doc_type)
    for chunk in chunks:
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, doc_type))
    _, bm25_targets = route_chunks([(c, doc_type) for c in chunks])
    bm25.build(bm25_targets)
    return store, bm25


@pytest.fixture
def ca():
    return generate_trust_bundle(TRUST_DOMAIN)


def test_policy_default_denies_unlisted_identity():
    unlisted = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/some-other-service")
    assert evaluate(unlisted, "kb.retrieval", "retrieve") == PolicyDecision.DENY


def test_policy_allows_the_requirement_agent_to_retrieve():
    agent_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    assert evaluate(agent_id, "kb.retrieval", "retrieve") == PolicyDecision.ALLOW


def test_gateway_allows_authorized_agent(tmp_path: Path, indexed_store, ca):
    store, bm25 = indexed_store
    ca_cert, ca_key = ca
    agent_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    agent_cert, _ = issue_leaf_svid(agent_id, ca_cert, ca_key)

    gateway = KBGateway([ca_cert], HashChainLogger(tmp_path / "audit.jsonl"))
    results = gateway.retrieve(agent_cert, "invalidateSession", store, bm25, top_k=1)
    assert results[0][0] == "git-AuthenticationService.java-3"


def test_gateway_denies_valid_cert_wrong_identity(tmp_path: Path, indexed_store, ca):
    store, bm25 = indexed_store
    ca_cert, ca_key = ca
    stranger_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/some-other-service")
    stranger_cert, _ = issue_leaf_svid(stranger_id, ca_cert, ca_key)

    gateway = KBGateway([ca_cert], HashChainLogger(tmp_path / "audit.jsonl"))
    with pytest.raises(AccessDenied):
        gateway.retrieve(stranger_cert, "invalidateSession", store, bm25, top_k=1)


def test_gateway_denies_untrusted_ca(tmp_path: Path, indexed_store, ca):
    store, bm25 = indexed_store
    ca_cert, _ca_key = ca
    other_ca_cert, other_ca_key = generate_trust_bundle("attacker.example")
    agent_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    forged_cert, _ = issue_leaf_svid(agent_id, other_ca_cert, other_ca_key)

    gateway = KBGateway([ca_cert], HashChainLogger(tmp_path / "audit.jsonl"))
    with pytest.raises(AccessDenied):
        gateway.retrieve(forged_cert, "invalidateSession", store, bm25, top_k=1)


def test_every_decision_is_logged_allow_and_deny(tmp_path: Path, indexed_store, ca):
    store, bm25 = indexed_store
    ca_cert, ca_key = ca
    agent_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    agent_cert, _ = issue_leaf_svid(agent_id, ca_cert, ca_key)
    stranger_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/some-other-service")
    stranger_cert, _ = issue_leaf_svid(stranger_id, ca_cert, ca_key)

    audit = HashChainLogger(tmp_path / "audit.jsonl")
    gateway = KBGateway([ca_cert], audit)

    gateway.retrieve(agent_cert, "invalidateSession", store, bm25, top_k=1)
    try:
        gateway.retrieve(stranger_cert, "invalidateSession", store, bm25, top_k=1)
    except AccessDenied:
        pass

    audit.verify()
    lines = audit.path.read_text().splitlines()
    assert len(lines) == 2


def test_retrieve_gated_rejects_a_bare_call_without_a_real_capability(indexed_store):
    store, bm25 = indexed_store
    with pytest.raises(PermissionError, match="RetrievalCapability"):
        retrieve_gated("not-a-real-capability", "invalidateSession", store, bm25, top_k=1)


def test_retrieval_capability_cannot_be_constructed_directly():
    from kb.zerotrust.spiffe_id import parse_spiffe_id

    with pytest.raises(PermissionError, match="cannot be constructed"):
        RetrievalCapability(b"forged-secret", parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent"))


def test_gateway_denies_revoked_agent(tmp_path: Path, indexed_store, ca):
    store, bm25 = indexed_store
    ca_cert, ca_key = ca
    agent_id = parse_spiffe_id(f"spiffe://{TRUST_DOMAIN}/agent/requirement-agent")
    agent_cert, _ = issue_leaf_svid(agent_id, ca_cert, ca_key)

    revocation_list = RevocationList()
    gateway = KBGateway([ca_cert], HashChainLogger(tmp_path / "audit.jsonl"), revocation_list)

    # allowed before revocation
    gateway.retrieve(agent_cert, "invalidateSession", store, bm25, top_k=1)

    revocation_list.revoke(agent_cert.serial_number)
    with pytest.raises(AccessDenied):
        gateway.retrieve(agent_cert, "invalidateSession", store, bm25, top_k=1)
