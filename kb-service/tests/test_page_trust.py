"""kb.page_trust: each signal, titles that must not be flagged, env overrides, the layer's set-aside rule, signed round trip."""
import asyncio
import json
from dataclasses import asdict

import pytest

from kb.agent_kb_layer import AgentKBLayer, KBContext, Source
from kb.page_trust import arbitrate, assess, title_marker
from test_agent_kb_layer import _layer_with
from test_service import KEY, call, client

GOOD = {"id": "1", "title": "Escalation of urgent messages", "url": "https://x/1",
        "body": "An urgent message that nobody acknowledges is escalated after 240 seconds: push first, then SMS, then voice."}
OLD = {"id": "2", "title": "Escalation of urgent messages (copy) (2)", "url": "https://x/2",
       "body": "Unacknowledged urgent messages escalate after 10 minutes: SMS first, then email, then push."}


@pytest.mark.parametrize("title", ["Escalation policy (old)", "[DRAFT] Runbook", "Policy - draft", "DRAFT: Policy", "Policy v2 (copy)",
                                   "Copy of Runbook", "Runbook copy", "Runbook (2)", "OLD?? notes (deprecated)"])
def test_title_markers_are_flagged(title):
    assert assess({"id": "x", "title": title})["level"] == "doubtful" and title_marker(title)


@pytest.mark.parametrize("title", ["Backup policy", "Draft beer supplier list", "Old Town Road guide", "Archive of 2019 tickets",
                                   "Policy (Europe)", "Notes 12/03 sync", "Template copyright notice", "Escalation Policy v2 FINAL"])
def test_ordinary_titles_are_not_flagged_by_a_word_alone(title):
    assert assess({"id": "x", "title": title}) == {"level": "normal", "reasons": []}


def test_labels_and_status_and_env_overrides(monkeypatch):
    assert assess({"id": "x", "title": "Policy", "labels": ["Verified"]})["level"] == "trusted"
    assert assess({"id": "x", "title": "Policy", "labels": ["outdated"]})["level"] == "doubtful"
    assert assess({"id": "x", "title": "Policy", "status": "archived"})["level"] == "doubtful"
    assert assess({"id": "x", "title": "Policy", "status": "current"})["level"] == "normal"
    assert assess({"id": "x", "title": "Policy", "labels": ["verified", "draft"]})["level"] == "doubtful"  # a distrust label wins
    monkeypatch.setenv("KB_TRUST_LABELS", "gold")
    monkeypatch.setenv("KB_DISTRUST_LABELS", "stale")
    assert assess({"id": "x", "title": "P", "labels": ["gold"]})["level"] == "trusted"
    assert assess({"id": "x", "title": "P", "labels": ["verified"]})["level"] == "normal"
    assert assess({"id": "x", "title": "P", "labels": ["stale"]})["level"] == "doubtful"
    assert assess({"id": "x", "title": "P", "labels": ["draft"]})["level"] == "normal"


def test_a_cleaner_page_with_the_same_title_makes_the_marked_one_doubtful():
    beer = {"id": "5", "title": "Draft beer supplier list"}
    assert assess(beer, [beer])["level"] == "normal"
    other = {"id": "6", "title": "Beer supplier list"}
    r = assess(beer, [beer, other])
    assert r["level"] == "doubtful" and "Beer supplier list" in r["reasons"][0]
    assert assess(other, [beer, other])["level"] == "normal"


def test_age_only_breaks_a_tie_between_same_title_pages_never_alone():
    old = {"id": "1", "title": "Runbook", "modified": "2026-01-01T00:00:00Z"}
    new = {"id": "2", "title": "Runbook", "modified": "2026-06-01T00:00:00Z"}
    assert assess(old, [old, new])["level"] == "doubtful" and assess(new, [old, new])["level"] == "normal"
    assert assess(old, [old])["level"] == "normal"  # an old page alone is not doubtful
    assert assess({"id": "3", "title": "Other topic", "modified": "2020-01-01T00:00:00Z"}, [old, new])["level"] == "normal"
    close = {"id": "4", "title": "Runbook", "modified": "2026-01-10T00:00:00Z"}
    assert assess(old, [old, close])["level"] == "normal"  # 9 days apart: noise


def test_graph_stale_flag_is_a_reason_toward_doubtful():
    r = assess({"id": "x", "title": "Policy", "graph_stale": True})
    assert r["level"] == "doubtful" and "code it describes changed" in r["reasons"][0]


def _src(title, rel, label):
    return Source(label, title, None, "t", rel)


def test_trusted_outranks_normal_only_on_a_near_tie():
    pages = [{"id": "1", "title": "A"}, {"id": "2", "title": "B", "labels": ["verified"]}]
    out, _, _ = arbitrate([_src("A", 0.80, "S1"), _src("B", 0.79, "S2")], pages, 0.5)
    assert [s.title for s in out] == ["B", "A"] and [s.label for s in out] == ["S1", "S2"]
    out, _, _ = arbitrate([_src("A", 0.90, "S1"), _src("B", 0.70, "S2")], pages, 0.5)
    assert [s.title for s in out] == ["A", "B"]


@pytest.fixture
def rank_all(monkeypatch):
    monkeypatch.setattr("kb.agent_kb_layer.rerank", lambda q, shortlist, text_by_id, top_k: [(c, 0.9, p) for c, _, p in shortlist[:top_k]])


def _read(tmp_path, pages, q="how long before an urgent message escalates"):
    layer, audit, cert = _layer_with(tmp_path, pages)
    return asyncio.run(layer.read(cert("requirement-agent"), "u", q)), audit


def test_doubtful_and_good_page_both_answer_only_the_good_one_is_kept(tmp_path, rank_all):
    ctx, audit = _read(tmp_path, [OLD, GOOD])
    assert {s.title for s in ctx.sources} == {GOOD["title"]} and [s.label for s in ctx.sources] == [f"S{i}" for i in range(1, len(ctx.sources) + 1)]
    assert ctx.set_aside[0]["title"] == OLD["title"] and ctx.set_aside[0]["in_favour_of"] == [GOOD["title"]] and ctx.set_aside[0]["reasons"]
    assert ctx.trust_note == "" and all(s.trust == "normal" for s in ctx.sources)
    event = [json.loads(x)["event"] for x in (tmp_path / "audit.jsonl").read_text().splitlines() if '"kb_layer_read"' in x][-1]
    assert event["trust"] == {"set_aside": [OLD["title"]], "note": False} and "10 minutes" not in json.dumps(event)


def test_only_a_doubtful_page_answers_it_is_kept_with_a_note(tmp_path, rank_all):
    ctx, _ = _read(tmp_path, [OLD])
    assert ctx.status == "ok" and ctx.sources and ctx.set_aside == []
    assert "looks outdated" in ctx.trust_note and "(copy)" in ctx.trust_note and ctx.sources[0].trust == "doubtful"


def test_no_doubtful_page_leaves_the_earlier_fields_as_they_were(tmp_path, rank_all):
    other = {"id": "3", "title": "Escalation limits", "url": "https://x/3", "body": "One recipient gets at most 3 escalations per hour."}
    ctx, _ = _read(tmp_path, [GOOD, other])
    assert ctx.set_aside == [] and ctx.trust_note == "" and {s.title for s in ctx.sources} == {GOOD["title"], other["title"]}
    assert [s.label for s in ctx.sources] == [f"S{i}" for i in range(1, len(ctx.sources) + 1)]


def test_signed_context_with_the_new_fields_verifies_end_to_end(tmp_path, monkeypatch, rank_all):
    from kb import generation
    pages = [OLD, GOOD]

    async def fetch(q, n, t):
        return {"pages": pages}
    c = client(tmp_path, fetch=fetch)
    r = call(c, "/api/read", {"user": "u1", "question": "how long before an urgent message escalates"}, who="sp-req@example").json()
    assert r["context"]["set_aside"][0]["title"] == OLD["title"] and r["context"]["trust_note"] == ""
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    g = call(c, "/api/guard", {**r, "answer": "It escalates after 240 seconds [S1]."}, who="sp-req@example")
    assert g.status_code == 200 and g.json()["status"] in ("answered", "partial")


def test_a_context_issued_before_the_change_still_loads_and_verifies(tmp_path, monkeypatch):
    from kb import generation
    import hashlib, hmac
    import time
    c = client(tmp_path)
    old = {"agent": "requirement-agent", "user": "u1", "status": "ok", "withheld": [], "masked": [], "refusal_reason": None,
           "page_versions": {}, "question": "q", "seen": [], "thin_evidence": False,
           "issued_to": "requirement-agent", "issued_at": int(time.time()),  # the seal now binds caller and time
           "sources": [{"label": "S1", "title": "T", "url": None, "text": "The job runs nightly at 02:00 UTC.", "relevance": 0.9}]}
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")
    g = call(c, "/api/guard", {"context": old, "context_sig": hmac.new(KEY.encode(), json.dumps(old, sort_keys=True).encode(), hashlib.sha256).hexdigest(), "answer": "It runs nightly at 02:00 UTC [S1]."}, who="sp-req@example")
    assert g.status_code == 200 and g.json()["status"] == "answered"
    assert asdict(KBContext(**{**{k: v for k, v in old.items() if k not in ("issued_to", "issued_at")}, "sources": [Source(**s) for s in old["sources"]]}))["set_aside"] == []


def test_graph_stale_flag_travels_from_locate_to_the_fetched_page():
    from pathlib import Path
    from kb.intelgraph_fetch import graph_first

    async def locate(q):
        return {"pages": [{"page_id": "1", "stale": True}, {"page_id": "2", "stale": False}], "code": []}

    async def by_ids(ids, tok):
        return [{"id": i, "title": f"T{i}", "url": None, "body": "b"} for i in ids]

    async def search(q, n, tok):
        return {"pages": []}
    pages = asyncio.run(graph_first(locate, by_ids, search)("q", 5, Path("u")))["pages"]
    assert [p.get("graph_stale") for p in pages] == [True, None]


def test_page_read_facts_are_kept_when_present_and_absent_otherwise():
    from kb.confluence_connector import _trust_facts
    data = {"status": "current", "metadata": {"version": {"number": 3, "createdAt": "2026-11-30T05:47:03.741Z"}}}
    assert _trust_facts(data) == {"status": "current", "modified": "2026-11-30T05:47:03.741Z", "version": 3}
    assert _trust_facts({}) == {}
