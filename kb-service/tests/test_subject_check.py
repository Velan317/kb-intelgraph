"""The failure: a request about the requirement agent was answered from an unrelated product's page."""
import asyncio
from pathlib import Path

import pytest

from kb import generation, grounding
from kb.agent_kb_layer import AgentKBLayer, KBContext, Source
from kb.audit_log import HashChainLogger
from kb.zerotrust.gateway import KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid

DOMAIN = "kb.internal"
ASK = "i want to add a upload feature my requirement agent"
OCR_PAGES = [{"id": str(i), "title": t, "url": f"https://x/wiki/{i}", "body": b} for i, (t, b) in enumerate([
    ("Image Capture OCR design", "Users select which images to upload via the Image Capture application. Upload sends each image to the OCR "
     "server. The upload screen lists images before upload. Upload retries when the network drops. " * 3),
    ("Add Manufacturers Feature", "Add the manufacturers feature to the admin screen. Upload a logo for each manufacturer."),
    ("Add User Feature", "Add the user feature. Upload an avatar."),
], 1)]
ABOUT = {"id": "9", "title": "File upload", "url": "https://x/wiki/9",
         "body": "The requirement agent reads uploaded files by conversation. Upload accepts PDF and DOCX files up to 10 MB."}
CODE = {"id": "code-1", "title": "requirement-agent/src/upload.py read_upload", "url": None, "code": True,
        "body": "def read_upload(conversation): return files_for(conversation)  # upload files by conversation"}


def make(tmp_path: Path, pages, monkeypatch, score=1.0):
    ca_cert, ca_key = generate_trust_bundle(DOMAIN)
    audit = HashChainLogger(tmp_path / "audit.jsonl")

    async def fetch(q, n, t):
        return {"pages": pages}
    layer = AgentKBLayer(KBGateway([ca_cert], audit), audit, tmp_path / "tokens", fetch=fetch)
    cert = issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/requirement-agent"), ca_cert, ca_key)[0]
    seen = {}

    def rerank(q, shortlist, text_by_id, top_k, **scope):  # the hosted model's failure: everything scores 10/10
        seen.update(scope)
        return [(cid, score, p) for cid, _, p in shortlist[:top_k]]
    monkeypatch.setattr("kb.agent_kb_layer.rerank", rerank)
    monkeypatch.delenv("KB_LLM", raising=False)
    return layer, cert, seen


def read(layer, cert, question=ASK):
    return asyncio.run(layer.read(cert, "alice@example.com", question))


def test_unrelated_product_is_refused_with_the_subject_reason(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, OCR_PAGES, monkeypatch)
    ctx = read(layer, cert)
    assert ctx.status == "refused" and ctx.sources == []
    assert ctx.refusal_reason == 'no page read is about "requirement agent"'
    assert ctx.thin_evidence  # retryable: other search words may fetch the right page
    assert (ctx.subject_terms, ctx.kind) == (["requirement", "agent"], "dev_request")


def test_page_about_the_subject_is_the_only_source(tmp_path, monkeypatch):
    layer, cert, seen = make(tmp_path, OCR_PAGES + [ABOUT], monkeypatch)
    ctx = read(layer, cert)
    assert ctx.status == "ok" and ctx.sources[0].label == "S1"
    assert {s.title for s in ctx.sources} == {"File upload"}
    assert seen == {"subject": "requirement agent", "topic": "upload feature"}  # the re-ranker is told what it scores for


def test_code_shaped_page_for_the_subject_is_accepted(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, OCR_PAGES + [CODE], monkeypatch)
    ctx = read(layer, cert)
    assert ctx.status == "ok" and {s.title for s in ctx.sources} == {CODE["title"]}


def test_request_without_subject_behaves_as_before(tmp_path, monkeypatch):
    layer, cert, seen = make(tmp_path, OCR_PAGES, monkeypatch)
    ctx = read(layer, cert, "how does the image upload work")
    assert ctx.status == "ok" and ctx.subject_terms == [] and seen == {}
    assert "Image Capture OCR design" in {s.title for s in ctx.sources}


def test_one_page_cannot_fill_every_slot_when_another_has_passages(tmp_path, monkeypatch):
    big = {"id": "7", "title": "Requirement Agent upload design", "url": "u",
           "body": "\n\n".join(f"Requirement agent upload step {i}: the agent upload handler stores chunk {i}. " + "It then records the result for the conversation and waits. " * 12 for i in range(12))}
    layer, cert, _ = make(tmp_path, [big, ABOUT], monkeypatch)
    ctx = read(layer, cert)
    counts = {t: sum(s.title == t for s in ctx.sources) for t in {s.title for s in ctx.sources}}
    assert max(counts.values()) <= 3 and len(counts) == 2


def test_a_single_qualifying_page_may_fill_the_slots(tmp_path, monkeypatch):
    big = {"id": "7", "title": "Requirement Agent upload design", "url": "u",
           "body": "\n\n".join(f"Requirement agent upload step {i}: the agent upload handler stores chunk {i}. " + "It then records the result for the conversation and waits. " * 12 for i in range(12))}
    layer, cert, _ = make(tmp_path, [big], monkeypatch)
    ctx = read(layer, cert)
    assert ctx.status == "ok" and len(ctx.sources) > 3


def _ctx(**kw):
    return KBContext(agent="requirement-agent", user="u", status="ok", question=ASK, subject_terms=["requirement", "agent"], **kw)


def test_guard_removes_a_supported_sentence_resting_on_an_off_subject_source(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, [], monkeypatch)
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED RELEVANT")
    ctx = _ctx(sources=[Source("S1", "File upload", None, "Upload accepts PDF files."),
                        Source("S2", "Image Capture OCR design", None, "Users select which images to upload.", on_subject=False)])
    g = layer.guard(cert, "Upload accepts PDF files [S1]. Users select which images to upload [S2].", ctx)
    assert g.status == "partial" and "PDF" in g.answer and "images" not in g.answer
    assert any(grounding.NOT_ANSWER in r for c in g.claims for r in c.reasons)


def test_guard_refuses_with_a_coverage_reason_when_nothing_is_left(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, [], monkeypatch)
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED RELEVANT")
    ctx = _ctx(sources=[Source("S1", "Image Capture OCR design", None, "Users select which images to upload.", on_subject=False)])
    g = layer.guard(cert, "Users select which images to upload [S1].", ctx)
    assert g.status == "refused" and "did not cover the request" in g.refusal_reason


def test_one_judge_call_also_says_off_topic(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, [], monkeypatch)
    calls = []

    def judge(system, user, max_tokens=400):
        calls.append(user)
        return "SUPPORTED OFF_TOPIC"
    monkeypatch.setattr(generation, "chat", judge)
    g = layer.guard(cert, "Upload accepts PDF files [S1].", _ctx(sources=[Source("S1", "File upload", None, "Upload accepts PDF files.")]))
    assert len(calls) == 1 and "REQUEST:" in calls[0]  # relevance rides on the support verdict: no extra call
    assert g.status == "refused" and "did not cover the request" in g.refusal_reason


def test_supported_on_subject_sentence_is_kept(tmp_path, monkeypatch):
    layer, cert, _ = make(tmp_path, [], monkeypatch)
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")  # a model that omits the 2nd word
    g = layer.guard(cert, "Upload accepts PDF files [S1].", _ctx(sources=[Source("S1", "File upload", None, "Upload accepts PDF files.")]))
    assert g.status == "answered" and "PDF" in g.answer


def test_llm_rerank_passes_the_subject_into_the_scoring_prompt(monkeypatch):
    from types import SimpleNamespace
    from kb import llm_rerank, reranking
    sent = {}

    class Client:
        class serving_endpoints:
            @staticmethod
            def query(name, messages, **kw):
                sent["system"], sent["user"] = messages[0].content, messages[1].content
                return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content='{"0": 1, "1": 9}'))])
    pytest.importorskip("databricks.sdk")
    monkeypatch.setattr(llm_rerank, "_client", lambda: Client)
    monkeypatch.setattr(reranking.local_models, "cross_encode", lambda q, texts: [0.0] * len(texts))
    monkeypatch.setenv("KB_RERANKER", "llm:ep")
    out = reranking.rerank("add upload", [("a", 0.0, {}), ("b", 0.0, {})], {"a": "other product upload", "b": "agent upload"}, 2,
                           subject="requirement agent", topic="upload feature")
    assert [c for c, _, _ in out] == ["b", "a"] and out[1][1] < 0.3 < out[0][1]  # "different product" scored 1 falls under the gate
    assert "SUBJECT: requirement agent" in sent["user"] and "different product" in sent["system"]
