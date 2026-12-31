"""kb.conversation: follow-ups and answers to our own question back continue the request; per person, bounded, cleared."""
from kb import conversation as cv
from kb.agent_kb_layer import Source


def test_small_talk_and_followups():
    assert cv.small_talk("hi") and cv.small_talk("What can you do?") == cv.CAPABILITY
    assert cv.small_talk("hi, what is the retry limit?") is None  # the question is read
    assert cv.small_talk("hi, what can you do?") == cv.CAPABILITY and not cv.small_talk("thanks").startswith("Hello")
    assert all(cv.looks_followup(q) for q in ("and what is its longest wait?", "what about for sms?", "who does it page?", "is that configurable?"))
    assert not any(cv.looks_followup(q) for q in ("How many files can one Lumen Scan batch hold?", "What happens to a message that fails?"))


def test_pick_answers_our_question_back():
    choices = [{"subject": "orbit-notify", "label": "orbit-notify"}, {"subject": "Pactline", "label": "Pactline"}]
    assert cv.pick("Orbit Notify", choices) == "orbit-notify"
    assert cv.pick("the second one", choices) == "Pactline" and cv.pick("last", choices) == "Pactline"
    assert cv.pick("the third one", choices) is None
    assert cv.pick("Lumen", choices) is None  # not one of the choices: a new request, never glued on as the subject
    assert cv.pick("Lumen", []) == "Lumen"  # nothing was offered ("which system?"): the person's own word
    assert cv.pick("How long are dead-letter entries kept in Orbit Notify?", choices) is None  # a question of its own: new request
    assert cv.pick("never mind", choices) is None and cv.pick("deployment runbook steps", choices) is None
    two = [{"subject": "orbit-notify", "label": "Orbit Notify"}, {"subject": "orbit-billing", "label": "Orbit Billing"}]
    assert cv.pick("orbit", two) is None and len(cv.matches("orbit", two)) == 2 and cv.pick("Orbit Billing", two) == "orbit-billing"
    asked = [{"question": "what is the retry limit?", "clarify": {"choices": two}}]
    assert cv.resolve("orbit", asked)["ask_again"]["choices"] == two  # ambiguous: asked again, nothing guessed
    assert not cv.resolve("never mind", asked)["resolved"] and not cv.resolve("deployment runbook steps", asked)["resolved"]


def test_resolve_and_turn():
    src = Source("S1", "Delivery Retry Policy", "u", "x", 0.9, page_id="41", space="ORBIT")
    first = cv.resolve("What is the retry policy in Orbit Notify?", [])
    assert not first["followup"] and first["previous"] is None
    turns = [cv.turn(first, [src], None)]
    again = cv.resolve("and what is its longest wait?", turns)
    assert again["followup"] and again["previous"] == "What is the retry policy in Orbit Notify?"
    assert again["carry"] == {"pages": ["41"], "spaces": ["ORBIT"]}
    turns.append(cv.turn(again, [], None))  # nothing cited: the carried pages stay
    third = cv.resolve("and who owns it?", turns)
    assert third["carry"]["pages"] == ["41"] and third["previous"].splitlines() == [
        "What is the retry policy in Orbit Notify?", "and what is its longest wait?"]
    assert not cv.resolve("and what about it in Lumen?", turns, lambda q, sp: "Lumen" in q)["followup"]  # another product: new topic
    asked = [cv.turn(cv.resolve("tell me about templates", []), [], {"question": "Which one?", "choices": [{"subject": "orbit-notify"}]})]
    got = cv.resolve("the first one", asked)
    assert got["resolved"] and got["question"] == "tell me about templates (subject: orbit-notify)"


def test_store_is_per_person_bounded_and_cleared(monkeypatch):
    store = cv.Conversations()
    for i in range(cv.TURNS + 3):
        store.add("a", {"question": str(i)})
    assert len(store.turns("a")) == cv.TURNS and store.turns("b") == []
    store.clear("a")
    assert store.turns("a") == []
    store.add("a", {"question": "x"})
    monkeypatch.setattr(cv.time, "time", lambda: 10 ** 12)  # long after the last turn
    assert store.turns("a") == []


def test_reply_numbers_citations_and_says_what_was_looked_at():
    from kb.agent_kb_layer import KBContext
    ctx = KBContext("intake-agent", "a", "ok", sources=[Source("S1", "A", "https://x/a", "t"), Source("S2", "B", "https://x/b", "t")])
    r = cv.reply(ctx, {"status": "answered", "answer": "Five tries [S2]. Thirty seconds first [S1][S2]."}, None, "answered")
    assert r["text"] == "Five tries [1]. Thirty seconds first [2][1]." and [s["title"] for s in r["sources"]] == ["B", "A"]
    miss = KBContext("intake-agent", "a", "refused", seen=["p"] * 12, read_spaces=["ORBIT", "LUMEN"], refusal_reason="evidence gate: 0.1")
    r = cv.reply(miss, None, None, "refused")
    assert r["kind"] == "not_found" and "12 pages" in r["text"] and "ORBIT, LUMEN" in r["text"] and cv.NARROW in r["text"]


def test_citations_are_structured_segments_and_unknown_labels_get_no_number():
    from kb.agent_kb_layer import KBContext
    sec = {"text": "Limits", "anchor": "Limits"}
    ctx = KBContext("intake-agent", "a", "ok", sources=[Source("S1", "A", "https://x/a", "t", section=sec),
                                                        Source("S2", "A", "https://x/a", "u", section=sec), Source("S3", "B", "https://x/b", "t")])
    r = cv.reply(ctx, {"status": "answered", "answer": "Set retries[2] to 5 [S1][S2]. No [S9]. B differs [S3]."}, None, "answered")
    assert [p.get("cite") for p in r["parts"] if "cite" in p] == [1, 2]  # "[2]" from the page is text, never a link
    assert r["text"] == "Set retries[2] to 5 [1]. No. B differs [2]." and [s["title"] for s in r["sources"]] == ["A", "B"]
