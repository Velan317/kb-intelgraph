"""Policy Enforcement Point (NIST SP 800-207's PEP) — the mediated layer
between the agent and the KB the user asked for. The agent no longer calls
kb.retrieval.retrieve directly; every call must present a SPIFFE X.509-SVID,
gets independently authenticated and authorized here, and the decision is
logged unconditionally (allow or deny) — the same classify->branch->
always-log shape as M2's security validation and every other guardrail in
this engagement.

Continuous verification, not session trust: authorization runs fresh on
every single call against the cert presented for THAT call — nothing is
cached from a prior handshake, so a revoked or expired SVID loses access on
its very next request, not at some later re-auth point. This is what makes
it zero-trust rather than perimeter security: there is no "inside the
network" shortcut, every request is independently evaluated.
"""
from __future__ import annotations

from cryptography import x509

from kb.audit_log import HashChainLogger
from kb.embedding_storage import LocalVectorStore
from kb.organization import BM25Index
from kb.retrieval import retrieve_gated
from kb.zerotrust.capability import _mint
from kb.zerotrust.policy import PolicyDecision, evaluate
from kb.zerotrust.spiffe_id import SpiffeId
from kb.zerotrust.svid import RevocationList, SvidVerificationError, verify_svid


class AccessDenied(PermissionError):
    pass


class KBGateway:
    def __init__(self, trust_bundle: list[x509.Certificate], audit: HashChainLogger, revocation_list: RevocationList | None = None):
        self._trust_bundle = trust_bundle
        self._audit = audit
        self._revocation_list = revocation_list

    def _authorize(self, peer_cert: x509.Certificate, resource: str, action: str) -> SpiffeId:
        try:
            spiffe_id = verify_svid(peer_cert, self._trust_bundle, self._revocation_list)
        except SvidVerificationError as exc:
            self._audit.append(
                {"event": "zerotrust_access", "decision": "deny", "reason": str(exc), "resource": resource, "action": action}
            )
            raise AccessDenied(str(exc)) from exc

        decision = evaluate(spiffe_id, resource, action)
        self._audit.append(
            {
                "event": "zerotrust_access", "decision": decision.value, "spiffe_id": spiffe_id.as_uri(),
                "resource": resource, "action": action,
            }
        )
        if decision == PolicyDecision.DENY:
            raise AccessDenied(f"{spiffe_id.as_uri()} is not authorized for {action} on {resource}")
        return spiffe_id

    def retrieve(
        self, peer_cert: x509.Certificate, query: str, vector_store: LocalVectorStore, bm25_index: BM25Index | None,
        top_k: int = 5, metadata_filter=None,
    ):
        spiffe_id = self._authorize(peer_cert, resource="kb.retrieval", action="retrieve")
        capability = _mint(spiffe_id)
        return retrieve_gated(capability, query, vector_store, bm25_index, top_k=top_k, metadata_filter=metadata_filter)


def demo() -> None:
    import tempfile
    from pathlib import Path

    from kb.embedding_storage import build_payload, embed
    from kb.ingestion import CodeConnector
    from kb.organization import route_chunks
    from kb.understanding import chunk_document, classify_document
    from kb.zerotrust.spiffe_id import parse_spiffe_id
    from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid

    ca_cert, ca_key = generate_trust_bundle("kb.vkatos.internal")
    agent_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent")
    agent_cert, _ = issue_leaf_svid(agent_id, ca_cert, ca_key)
    stranger_id = parse_spiffe_id("spiffe://kb.vkatos.internal/agent/some-other-service")
    stranger_cert, _ = issue_leaf_svid(stranger_id, ca_cert, ca_key)

    store = LocalVectorStore()
    bm25 = BM25Index()
    java = next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))
    doc_type = classify_document(java)
    chunks = chunk_document(java, doc_type)
    for chunk in chunks:
        store.upsert(chunk.chunk_id, embed(chunk.text), build_payload(java, chunk, doc_type))
    _, bm25_targets = route_chunks([(c, doc_type) for c in chunks])
    bm25.build(bm25_targets)

    with tempfile.TemporaryDirectory() as tmp:
        audit = HashChainLogger(Path(tmp) / "zerotrust_audit.jsonl")
        gateway = KBGateway([ca_cert], audit)

        results = gateway.retrieve(agent_cert, "invalidateSession", store, bm25, top_k=1)
        assert results and results[0][0] == "git-AuthenticationService.java-3"

        try:
            gateway.retrieve(stranger_cert, "invalidateSession", store, bm25, top_k=1)
            raise AssertionError("an unauthorized (but validly signed) SPIFFE ID was allowed through")
        except AccessDenied:
            pass

        audit.verify()  # both the allow and the deny were logged, chain intact
    print("gateway demo OK")


if __name__ == "__main__":
    demo()
