import pytest

pytest.importorskip("fastembed")  # real-model checks; models cache to ~/.cache/kb-models after first run

from kb.embedding_storage import cosine_similarity, embed, embed_many, embed_query, embedding_backend  # noqa: E402
from kb.reranking import rerank  # noqa: E402


def test_hash_backend_is_default_and_unknown_backend_fails_loudly(monkeypatch):
    monkeypatch.delenv("KB_EMBEDDING_BACKEND", raising=False)
    assert embedding_backend() == "hash" and len(embed("x")) == 128
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "openai")
    with pytest.raises(ValueError):
        embed("x")


def test_local_backend_is_semantic_not_token_overlap(monkeypatch):
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "local")
    login, billing = embed_many([
        "Users sign in with their email address and password.",
        "Nightly billing retries use exponential backoff.",
    ])
    query = embed_query("how does authentication work")  # shares no words with either passage
    assert len(query) == 384
    assert cosine_similarity(query, login) > cosine_similarity(query, billing)


def test_rerank_puts_the_answer_first_with_absolute_scores():
    candidates = [("noise", 0.9, {"artifact_id": "a"}), ("answer", 0.2, {"artifact_id": "b"})]
    text = {"noise": "Bananas are yellow and rich in potassium.", "answer": "Paris is the capital of France."}
    out = rerank("what is the capital of France", candidates, text, top_k=2)
    assert [cid for cid, _, _ in out] == ["answer", "noise"]
    assert out[0][1] > 0.9 and out[1][1] < 0.1  # relevance, not a per-query rescale
    assert out[0][2]["retrieval_rank"] == 2  # provenance of the original ranking kept



def test_a_bad_rerank_reply_is_logged_by_type_only(monkeypatch, caplog):
    import sys
    import types
    from kb import llm_rerank, local_models
    serving = types.ModuleType("databricks.sdk.service.serving")
    serving.ChatMessage = lambda role, content: None
    serving.ChatMessageRole = types.SimpleNamespace(SYSTEM="s", USER="u")
    monkeypatch.setitem(sys.modules, "databricks.sdk.service.serving", serving)
    msg = types.SimpleNamespace(content="The passage says the admin password is hunter2")
    resp = types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(message=msg)])
    monkeypatch.setattr(llm_rerank, "_client", lambda: types.SimpleNamespace(serving_endpoints=types.SimpleNamespace(query=lambda **kw: resp)))
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [0.0 for _ in texts])
    monkeypatch.setenv("KB_RERANKER", "llm:stub")
    rerank("q", [("c1", 1.0, {})], {"c1": "the admin password is hunter2"}, 1)
    assert "LLM re-rank failed" in caplog.text and "hunter2" not in caplog.text


def test_a_failed_hosted_rerank_marks_its_stage(monkeypatch):
    from kb import llm_rerank, local_models, trace
    monkeypatch.setattr(llm_rerank, "scores", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [0.0 for _ in texts])
    monkeypatch.setenv("KB_RERANKER", "llm:stub")
    t = trace.start("x")
    rerank("q", [("c1", 1.0, {})], {"c1": "x"}, 1)
    assert {"stage": "llm_rerank", "error": "TimeoutError"}.items() <= t["stages"][0].items()
