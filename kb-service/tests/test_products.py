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
    s = lambda t, r, sp: Source("S", t, "u", "x", r, space=sp)  # noqa: E731
    assert products.mixed([s("Data Retention", 0.9, "ORBIT"), s("Batch Upload Storage", 0.9, "LUMEN")]) == ["ORBIT", "LUMEN"]
    assert products.mixed([s("Data Retention", 0.9, "ORBIT"), s("Batch Upload Storage", 0.1, "LUMEN")]) == []
    # each source's own space, never a title lookup: "Overview" in another product is not this source
    assert products.mixed([s("Overview", 0.9, "ORBIT"), s("Retry policy", 0.9, "ORBIT")]) == []


def test_a_space_key_that_is_an_ordinary_word_does_not_name_its_product():
    orbit = dict(ORBIT, space_name="Orbit Notify")
    portal = {"id": "5", "title": "Getting started", "url": "u5", "space": "API", "space_name": "Developer Portal", "body": "x"}
    assert products.named("what is the api rate limit in production?", [orbit, portal]) == set()
    assert products.named("what is the orbit rate limit?", [orbit, portal]) == {"Orbit Notify"}  # a key short for the name
    assert products.named("rate limit of the developer portal", [orbit, portal]) == {"Developer Portal"}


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


def test_title_names_the_product_when_the_key_is_short_for_it():
    pact = {"id": "3", "title": "Pactline: Contract Templates", "url": "u3", "space": "PACT", "space_name": "PACT", "body": "x"}
    adr = {"id": "4", "title": "ADR-003: Token Bucket", "url": "u4", "space": "ORBIT", "space_name": "ORBIT", "body": "x"}
    assert products.title_name(pact) == "Pactline" and products.title_name(adr) == ""
    assert products.named("how many templates can pactline hold", [ORBIT, pact]) == {"PACT"}
    assert products.named("adr-003 token bucket", [ORBIT, adr]) == set()


def test_my_codebase_names_the_products_of_my_repositories(setup, monkeypatch):  # noqa: F811
    from kb import local_models
    layer, _, fetch, cert = setup

    async def two(question, max_pages, token_file):
        return {"pages": [ORBIT, LUMEN]}
    layer._fetch, layer._repos = two, lambda: ["orbit-notify"]
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0] * len(texts))
    ctx = asyncio.run(layer.read(cert("intake-agent"), "a@example.com", "i want to add a purge feature to my existing codebase"))
    assert {s.title for s in ctx.sources} <= {"Data Retention"} and ctx.products == []
    assert ctx.read_spaces == ["LUMEN", "ORBIT"]
