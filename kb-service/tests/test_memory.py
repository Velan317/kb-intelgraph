import asyncio
import re
from datetime import timedelta

import pytest

from kb import generation, memory
from kb.agent_kb_layer import AgentKBLayer
from kb.audit_log import HashChainLogger
from kb.grounding import ClaimCheck, GroundingResult
from kb.memory import MemoryStore
from kb.zerotrust.gateway import AccessDenied, KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid

AGENT, ALICE, BOB = "requirement-agent", "alice@example.com", "bob@example.com"
SOURCES = [{"label": "S1", "title": "Ledger Reconciliation Service", "url": "https://x/wiki/1", "version": "v1"},
           {"label": "S2", "title": "Payments Runbook", "url": "https://x/wiki/2", "version": "p1"}]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", text.lower()) if len(w) > 3}


def fake_rerank(query, shortlist, text_by_id, top_k):
    """Offline stand-in for the cross-encoder: share of query words found in the text."""
    q = _words(query)
    scored = [(cid, len(q & _words(text_by_id[cid])) / (len(q) or 1), p) for cid, _, p in shortlist]
    return sorted(scored, key=lambda r: (-r[1], r[0]))[:top_k]


@pytest.fixture(autouse=True)
def offline_rerank(monkeypatch):
    monkeypatch.setattr(memory, "rerank", fake_rerank)


def claim(text, cites, ok=True, disclaimer=False):
    return ClaimCheck(text=text, citations=cites, anchors=[], disclaimer=disclaimer,
                      reasons=[] if ok else ["missing anchor 900"])


RESULT = GroundingResult("partial", "The reconciliation job runs nightly at 02:00 UTC [S1]. Refunds are retried 3 times [S2].", [
    claim("The reconciliation job runs nightly at 02:00 UTC [S1].", ["S1"]),
    claim("Refunds are retried 3 times [S2].", ["S2"]),
    claim("Mismatches above 900 USD page on-call [S1].", ["S1"], ok=False),       # failed the guard
    claim("The sources do not specify the retention period [S1].", ["S1"], disclaimer=True),  # a hedge, not a fact
    claim("Exports go to S3.", []),                                               # uncited
])


def test_record_consolidates_only_verified_cited_claims_and_reinforces_repeats(tmp_path):
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    store = MemoryStore(audit=audit)
    out = store.record(AGENT, ALICE, "When does ledger reconciliation run?", RESULT, SOURCES)
    assert out["facts_added"] == 2 and out["facts_reinforced"] == 0

    again = store.record(AGENT, ALICE, "Reconciliation schedule?", GroundingResult(
        "answered", "x", [claim("The reconciliation job runs  nightly at 02:00 UTC [S1].", ["S1"])]), SOURCES)
    assert again == {**again, "facts_added": 0, "facts_reinforced": 1}

    facts = store.search_facts(AGENT, ALICE, "when does the reconciliation job run")
    assert facts[0]["fact"] == "The reconciliation job runs nightly at 02:00 UTC."  # citation markers stripped
    assert facts[0]["hits"] == 2 and facts[0]["sources"][0]["title"] == "Ledger Reconciliation Service"
    assert not any("900" in f["fact"] or "retention" in f["fact"] or "S3" in f["fact"]
                   for f in store.search_facts(AGENT, ALICE, "mismatches retention exports refunds", top_k=10))

    # audit holds hashes/counts, never the question or answer text
    log = (tmp_path / "audit.jsonl").read_text()
    assert "kb_memory" in log and "reconciliation" not in log.lower()
    audit.verify()


def test_search_is_gated_so_unrelated_queries_return_nothing():
    store = MemoryStore()
    store.record(AGENT, ALICE, "When does ledger reconciliation run?", RESULT, SOURCES)
    assert store.search_facts(AGENT, ALICE, "kubernetes ingress certificate rotation") == []
    assert store.search_episodes(AGENT, ALICE, "kubernetes ingress certificate rotation") == []
    assert store.search_facts(AGENT, ALICE, "refunds retried")[0]["fact"] == "Refunds are retried 3 times."


def test_memory_is_isolated_per_user_and_per_agent():
    store = MemoryStore()
    store.record(AGENT, ALICE, "When does ledger reconciliation run?", RESULT, SOURCES)
    assert store.search_facts(AGENT, BOB, "reconciliation job run") == []
    assert store.search_episodes(AGENT, BOB) == []
    assert store.search_facts("functional-test-case", ALICE, "reconciliation job run") == []
    assert store.search_facts(AGENT, ALICE, "reconciliation job run")


def test_episodes_rank_by_relevance_then_recency_and_list_newest_first():
    store, now = MemoryStore(), memory._now()
    refused = GroundingResult("refused", "", [], "evidence gate")
    store.record(AGENT, ALICE, "ledger reconciliation schedule", refused, SOURCES, at=now - timedelta(days=30))
    store.record(AGENT, ALICE, "ledger reconciliation schedule", RESULT, SOURCES, at=now - timedelta(hours=1))
    store.record(AGENT, ALICE, "payments refund retry policy", RESULT, SOURCES, at=now - timedelta(days=2))

    hits = store.search_episodes(AGENT, ALICE, "ledger reconciliation schedule")
    assert [h["status"] for h in hits[:2]] == ["partial", "refused"]  # same relevance: the recent one wins
    assert hits[0]["relevance"] == hits[1]["relevance"] and hits[0]["score"] > hits[1]["score"]
    assert hits[0]["sources"] == [{"title": "Ledger Reconciliation Service", "url": "https://x/wiki/1"},
                                  {"title": "Payments Runbook", "url": "https://x/wiki/2"}]  # cited by kept claims only

    recent = store.search_episodes(AGENT, ALICE)
    assert [e["question"] for e in recent] == ["ledger reconciliation schedule", "payments refund retry policy",
                                               "ledger reconciliation schedule"]
    assert len(store.search_episodes(AGENT, ALICE, since=now - timedelta(days=7))) == 2


def test_changed_page_drops_its_facts_unchanged_page_keeps_them():
    store = MemoryStore()
    store.record(AGENT, ALICE, "q", RESULT, SOURCES)
    assert store.drop_stale(AGENT, ALICE, {"https://x/wiki/1": "v1", "https://x/wiki/2": "p1"}) == 0
    assert store.drop_stale(AGENT, ALICE, {"https://x/wiki/1": "v2"}) == 1  # ledger page edited
    assert store.search_facts(AGENT, ALICE, "reconciliation job run") == []
    assert store.search_facts(AGENT, ALICE, "refunds retried")  # other page untouched


def test_forget_and_retention(tmp_path):
    store = MemoryStore(str(tmp_path / "memory.db"))  # durable mode: survives a reopen
    store.record(AGENT, ALICE, "old question about reconciliation", RESULT, SOURCES, at=memory._now() - timedelta(days=100))
    store.record(AGENT, BOB, "reconciliation", RESULT, SOURCES)
    reopened = MemoryStore(str(tmp_path / "memory.db"))
    assert reopened.purge_episodes(older_than_days=90) == 1
    assert reopened.search_episodes(AGENT, ALICE) == []
    assert reopened.search_facts(AGENT, ALICE, "reconciliation job run")  # facts outlive episodes
    reopened.forget(AGENT, BOB)
    assert reopened.search_episodes(AGENT, BOB) == [] and reopened.search_facts(AGENT, BOB, "reconciliation job run") == []


def test_rows_from_another_embedding_backend_are_reembedded(monkeypatch):
    store = MemoryStore()
    store.record(AGENT, ALICE, "q", RESULT, SOURCES)
    store._db.execute("UPDATE facts SET vector='[0.0]', backend='other'")
    assert store.search_facts(AGENT, ALICE, "reconciliation job run")
    assert {r[0] for r in store._db.execute("SELECT backend FROM facts")} == {"hash"}


# ---- through the shared agent layer ----------------------------------------------------------------

DOMAIN = "kb.vkatos.internal"
PAGE = {"id": "1", "title": "Ledger Reconciliation Service", "url": "https://x/wiki/1",
        "body": "The ledger reconciliation job runs nightly at 02:00 UTC and writes mismatches to the recon_exceptions table."}


def test_layer_remember_recall_and_page_edit_invalidation(tmp_path, monkeypatch):
    ca_cert, ca_key = generate_trust_bundle(DOMAIN)
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    pages = {"body": PAGE["body"]}

    async def fetch(question, max_pages, token_file):
        return {"pages": [{**PAGE, "body": pages["body"]}]}

    layer = AgentKBLayer(KBGateway([ca_cert], audit), audit, tmp_path / "tokens", fetch=fetch, memory=MemoryStore(audit=audit))
    cert = lambda name: issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/{name}"), ca_cert, ca_key)[0]  # noqa: E731
    monkeypatch.setattr("kb.agent_kb_layer.rerank", lambda q, s, t, k: [(cid, 0.9, p) for cid, _, p in s[:k]])
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    agent, question = cert(AGENT), "When does ledger reconciliation run?"

    ctx = asyncio.run(layer.read(agent, ALICE, question))
    result = layer.guard(agent, "The reconciliation job runs nightly at 02:00 UTC [S1].", ctx)
    assert layer.remember(agent, ALICE, question, ctx, result)["facts_added"] == 1
    assert layer.recall(agent, ALICE, "reconciliation job nightly", "facts")[0]["fact"].endswith("02:00 UTC.")
    assert layer.recall(agent, ALICE, "ledger reconciliation", "episodes")[0]["question"] == question

    # functional-test-case can read Confluence but has no kb.memory grant
    with pytest.raises(AccessDenied):
        layer.recall(cert("functional-test-case"), ALICE, "reconciliation", "facts")

    # the page is edited -> the next read drops the fact verified against the old text
    pages["body"] = PAGE["body"].replace("02:00", "04:00")
    asyncio.run(layer.read(agent, ALICE, question))
    assert layer.recall(agent, ALICE, "reconciliation job nightly", "facts") == []
    assert layer.recall(agent, ALICE, "ledger reconciliation", "episodes")  # history stays
    audit.verify()


def test_cosine_signal_rescues_a_match_the_cross_encoder_scores_zero(monkeypatch):
    store = MemoryStore()
    store.record(AGENT, ALICE, "q", RESULT, SOURCES)
    monkeypatch.setattr(memory, "rerank", lambda q, s, t, top_k: [(cid, 0.0, p) for cid, _, p in s][:top_k])
    assert store.search_facts(AGENT, ALICE, "reconciliation job runs nightly") == []  # hash backend: no cosine bar
    monkeypatch.setattr(memory, "COSINE_GATE", {"hash": 0.5})
    hits = store.search_facts(AGENT, ALICE, "reconciliation job runs nightly")
    assert [h["fact"] for h in hits] == ["The reconciliation job runs nightly at 02:00 UTC."] and hits[0]["relevance"] >= 0.5
    assert store.search_facts(AGENT, ALICE, "kubernetes ingress certificate rotation") == []
