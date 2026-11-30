from kb import local_models


def test_passage_vectors_are_embedded_once_per_text(monkeypatch):
    seen = []

    class Fake:
        def passage_embed(self, texts, batch_size):
            seen.extend(texts)
            return [[float(len(t)), 1.0] for t in texts]
    monkeypatch.setattr(local_models, "embedding_model", lambda: Fake())
    monkeypatch.setattr(local_models, "_vectors", type(local_models._vectors)())
    assert local_models.embed_passages(["aa", "b", "aa"]) == [[2.0, 1.0], [1.0, 1.0], [2.0, 1.0]]
    assert local_models.embed_passages(["b", "ccc"]) == [[1.0, 1.0], [3.0, 1.0]]
    assert seen == ["aa", "b", "ccc"]  # repeats and re-reads cost nothing


def test_precomputed_vectors_are_found_by_a_later_process(monkeypatch, tmp_path):
    from kb import precompute
    calls = []

    class Fake:
        def passage_embed(self, texts, batch_size):
            calls.extend(texts)
            return [[1.0, 0.0] for _ in texts]
    monkeypatch.setenv("KB_VECTOR_DB", str(tmp_path / "vec.db"))
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "local")
    monkeypatch.setattr(local_models, "embedding_model", lambda: Fake())
    local_models._vector_db.cache_clear()
    page = {"id": "1", "title": "Retry policy", "body": "Retries back off exponentially, capped at 30 seconds."}
    monkeypatch.setattr(local_models, "_vectors", type(local_models._vectors)())
    assert precompute.warm([page]) >= 1
    embedded = len(calls)
    monkeypatch.setattr(local_models, "_vectors", type(local_models._vectors)())  # a new process: empty memory
    local_models._vector_db.cache_clear()
    from kb.agent_kb_layer import embedding_text, passages
    local_models.embed_passages([embedding_text(a, c) for a, c, _ in passages([page])])  # what a question embeds
    assert len(calls) == embedded  # the question path embedded nothing: every passage came from the store
    local_models._vector_db.cache_clear()


def test_nearest_pages_ranks_pages_by_stored_passage_vectors(monkeypatch, tmp_path):
    from kb import precompute
    from kb.agent_kb_layer import embedding_text, passages
    topic = lambda t: [1.0, 0.0] if "retry" in t.lower() else [0.0, 1.0]

    class Fake:
        def passage_embed(self, texts, batch_size):
            return [topic(t) for t in texts]

        def query_embed(self, texts):
            import numpy as np
            return [np.array(topic(t)) for t in texts]
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "local")
    monkeypatch.setattr(local_models, "embedding_model", lambda: Fake())
    monkeypatch.setattr(local_models, "_vectors", type(local_models._vectors)())
    monkeypatch.setattr(local_models, "_page_index", [None, None])
    local_models._vector_db.cache_clear()
    monkeypatch.delenv("KB_VECTOR_DB", raising=False)
    assert local_models.nearest_pages("retry?") == []  # no store: the caller keeps graph + search
    local_models._vector_db.cache_clear()
    monkeypatch.setenv("KB_VECTOR_DB", str(tmp_path / "vec.db"))
    pages = [{"id": "1", "title": "Retry policy", "body": "Retry with backoff."}, {"id": "2", "title": "Logging", "body": "Logs rotate daily."}]
    precompute.warm(pages)
    assert local_models.nearest_pages("how do we retry") == ["1", "2"] and local_models.nearest_pages("log files", n=1) == ["2"]
    precompute.warm([{"id": "2", "title": "Retry budget", "body": "Retry at most three times."}])  # page 2 changed
    db = local_models._vector_db()
    now = {embedding_text(a, c) for a, c, _ in passages([{"id": "2", "title": "Retry budget", "body": "Retry at most three times."}])}
    assert db.execute("SELECT count(*) FROM passage WHERE page = '2'").fetchone()[0] == len(now)  # its old passages are gone
    assert set(local_models.nearest_pages("log files", n=1)) <= {"1", "2"} and local_models._page_index[0] is not None
    local_models._vector_db.cache_clear()
