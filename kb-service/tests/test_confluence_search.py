import asyncio

from kb.confluence_search import collect_pages, named_titles, quotes, requirement_to_terms, title_hits


def test_terms_keep_abbreviations_and_codes_and_drop_request_boilerplate():
    assert requirement_to_terms("Build a new HA module for the CI DB. Create the HLD from the existing HA page.") == ["ha", "ci", "db"]
    assert "429" in requirement_to_terms("Fix needed: our API returns 429 to valid clients.")
    long = "We need to build a new module that pages the on-call engineer when a database transaction runs for too long. " \
           "Create the HLD from the existing Patroni long running transaction alert runbook."
    assert "patroni" in requirement_to_terms(long)


def test_title_hits_matches_plurals_and_hyphenated_terms():
    assert title_hits(["cronjobs"], "CronJob controller") == 1
    assert title_hits(["service-to-service", "auth"], "Service to Service Auth LLD") == 2
    assert title_hits(["dns"], "Pod scheduling") == 0


def test_named_page_is_not_crowded_out_by_the_strict_pass():
    hit = lambda pid, title: {"content": {"id": pid, "title": title}}  # noqa: E731
    results = {
        "strict": [hit(str(i), f"Unrelated {i}") for i in range(10)],  # fills every slot on its own
        "title": [hit("named", "Configurable Pod DNS")],
        "loose": [hit("0", "Unrelated 0")],
    }
    calls = []

    async def search(cql, limit):
        label = "strict" if "text ~ \"" in cql and " OR " not in cql else ("title" if "title ~" in cql else "loose")
        calls.append(label)
        return {"data": {"results": results[label], "totalSize": len(results[label])}}

    async def body(h):
        return {"id": h["content"]["id"], "title": h["content"]["title"], "body": ""}

    out = asyncio.run(collect_pages("Configurable Pod DNS enhancement: add a custom name server field", 10, search, body))
    assert calls == ["strict", "title", "loose"]
    assert [p["id"] for p in out["pages"]][0] == "named" and len(out["pages"]) == 10


def test_camelcase_titles_and_user_story_roles():
    assert title_hits(["patroni", "transaction"], "PatroniLongRunningTransactionDetected") == 2
    assert title_hits(["scheduled", "jobs"], "KEP-19: CronJobs (previously ScheduledJobs)") == 2
    story = requirement_to_terms("As a platform engineer I want retries with exponential backoff")
    assert "platform" not in story and "engineer" not in story and "backoff" in story


def test_named_titles_full_title_first_then_named_phrase():
    titles = ["PostgreSQL HA", "Traffic Cessation Alerts", "PatroniLongRunningTransactionDetected"]
    assert named_titles("Create the HLD from the existing HA page.", titles) == ["PostgreSQL HA"]
    assert named_titles("PatroniLongRunningTransactionDetected fix: from the alert runbook.", titles) == [titles[2]]
    assert named_titles("Create the fix design from the runbook.", titles) == []


def test_deep_candidates_need_a_strong_title_match():
    hit = lambda pid, title: {"content": {"id": pid, "title": title}}  # noqa: E731
    loose = [hit(str(i), f"Other {i}") for i in range(12)] + [hit("deep", "Patroni transaction alert"), hit("weak", "Alert noise")]

    async def search(cql, limit):
        r = loose if " OR " in cql and "text ~" in cql else []
        return {"data": {"results": r[:limit], "totalSize": len(r)}}

    async def body(h):
        return {"id": h["content"]["id"], "title": h["content"]["title"], "body": ""}

    out = asyncio.run(collect_pages("patroni transaction alert", 10, search, body))
    ids = [p["id"] for p in out["pages"]]
    assert ids[0] == "deep" and "weak" not in ids  # past the first 10, only a strong title match earns a slot


def test_a_page_the_request_quotes_is_recognised():
    caption = "![eShopOnContainers reference application development architecture.](./media/arch.png)"
    assert quotes("eShopOnContainers reference application development architecture figure: test cases", caption)
    assert not quotes("Generate functional test cases for the new design", "Generate functional test cases for the new design")


def test_more_specific_title_the_request_describes_is_also_named():
    titles = ["HTTP Router", "HTTP Router: On-Call Survival Guide", "HTTP Router: Architecture Decision Records"]
    got = named_titles("The HTTP Router on-call guide mentions a dual-token rotation. How far ahead does it rotate?", titles)
    assert got == ["HTTP Router: On-Call Survival Guide"]  # the page meant; not the ADR page (its words aren't said)


def test_a_short_generic_title_inside_a_question_does_not_take_over():
    titles = ["Semantic Search", "Adding Semantic Search Collections", "Kustomize"]
    q = "For a new semantic search collection class, which method do I call to keep its records synced?"
    assert named_titles(q, titles) == []  # "Semantic Search" is the topic, not a page the user asked for
    assert named_titles("Create the design from the Kustomize page.", titles) == ["Kustomize"]  # named by phrase
