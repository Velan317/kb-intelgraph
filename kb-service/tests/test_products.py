"""kb.products: a request that names a product gets only that product's pages; one that names none, with gate-passing
evidence from two products, is asked back."""
import asyncio

from kb import products
from kb.agent_kb_layer import Source
from tests.test_agent_kb_layer import setup  # noqa: F401  (fixture)

ORBIT = {"id": "1", "title": "Data Retention", "url": "u1", "space": "ORBIT", "space_name": "ORBIT",
         "body": "Delivery records are purged nightly after 35 days by the purge job."}
LUMEN = {"id": "2", "title": "Batch Upload Storage", "url": "u2", "space": "LUMEN", "space_name": "LUMEN",
         "body": "Uploaded scans are purged nightly after 35 days by the purge job."}


def test_named_keep_and_mixed():
    assert products.named("orbit: how long are records kept?", [ORBIT, LUMEN]) == {"ORBIT"}
    assert products.named("how long are records kept?", [ORBIT, LUMEN]) == set()
    code = {"id": "c", "title": "purge.py", "body": "", "code": True}
    assert products.keep_named([ORBIT, LUMEN, code], {"ORBIT"}) == [ORBIT, code]
    s = lambda t, r: Source("S", t, "u", "x", r)  # noqa: E731
    assert products.mixed([s("Data Retention", 0.9), s("Batch Upload Storage", 0.9)], [ORBIT, LUMEN]) == ["ORBIT", "LUMEN"]
    assert products.mixed([s("Data Retention", 0.9), s("Batch Upload Storage", 0.1)], [ORBIT, LUMEN]) == []


def test_the_layer_asks_back_or_filters(setup, monkeypatch):  # noqa: F811
    from kb import local_models, request_kinds
    layer, _, fetch, cert = setup

    async def two(question, max_pages, token_file):
        return {"pages": [ORBIT, LUMEN]}
    layer._fetch = two
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0] * len(texts))
    ctx = asyncio.run(layer.read(cert("intake-agent"), "a@example.com", "when are old records purged?"))
    assert ctx.status == "refused" and ctx.sources == [] and ctx.products == ["ORBIT", "LUMEN"]
    assert request_kinds.clarify(None, None, ctx)["choices"][0]["subject"] == "ORBIT"
    ctx = asyncio.run(layer.read(cert("intake-agent"), "a@example.com", "orbit: when are old records purged?"))
    assert ctx.status == "ok" and {s.title for s in ctx.sources} == {"Data Retention"}
