"""The console's conversation end to end: a follow-up carries the subject and cited pages, an answer to our question back
continues the request, small talk reads nothing, and a conversation is one person's only and ends on sign-out."""
from kb.intelgraph_fetch import CARRY
from tests.test_request_kinds import MINE, OTHER, ME, make  # noqa: F401  (fixture)

B = {"X-Forwarded-Email": "other@x", "X-KB-Console": "1"}


def test_followup_question_back_small_talk_and_isolation(make, monkeypatch):  # noqa: F811
    seen = []
    with make([MINE, OTHER], llm=True) as c:
        ask = lambda q, h=ME, **kw: c.post("/console/api/ask", json={"question": q, **kw}, headers=h).json()  # noqa: E731
        assert c.get("/console/api/progress/" + "0" * 16, headers=ME).json() == {"stage": None}  # nothing running for this person
        assert c.get("/console/api/progress/" + "0" * 16).status_code == 401
        hi = ask("hi")
        assert hi["outcome"] == "chat" and "documentation" in hi["reply"]["text"] and not hi["trace"]["counts"]
        first = ask("how long is an attachment upload stored in orbit notify?", new=True)
        assert first["conversation"] == {"turn": 1, "followup": False, "resolved": False, "subject": first["subject"]}
        assert first["reply"]["kind"] == "answer" and "[1]" in first["reply"]["text"] and first["reply"]["sources"][0]["n"] == 1
        nxt = ask("and how big can it be?")
        assert nxt["conversation"]["followup"] and nxt["conversation"]["turn"] == 2
        other = ask("and how big can it be?", B)  # someone else: nothing to follow
        assert not other["conversation"]["followup"] and other["conversation"]["turn"] == 1
        c.post("/console/api/sign-out", headers=ME)
        assert not ask("and how big can it be?")["conversation"]["followup"]  # signing out ended it
        vague = ask("tell me about upload", new=True)
        assert vague["clarify"]["choices"]  # our question back: the reply "the first one" answers it
        got = ask("the first one")
        assert got["conversation"]["resolved"] and not got.get("clarify")


def test_carried_pages_are_read_first_in_the_same_batch():
    import asyncio
    from kb.intelgraph_fetch import graph_first
    asked = []

    async def by_ids(ids, tok):
        asked.append(list(ids))
        return [{"id": i, "title": i, "url": None, "body": "x"} for i in ids]

    async def search(q, n, tok):
        return {"pages": []}

    async def locate(q, live=None):
        return {"pages": [{"page_id": "2"}], "code": [], "changes": [], "issues": []}
    fetch = graph_first(locate, by_ids, search, nearest=lambda q: [])
    token = CARRY.set(["9"])
    try:
        asyncio.run(fetch("q", 30, None))
    finally:
        CARRY.reset(token)
    assert sum(asked, []) == ["9", "2"]  # the same pooled read, the carried page first


def test_model_down_is_no_answer_agentic_outage_keeps_the_read_and_a_related_error_keeps_the_reply(make, monkeypatch, capsys):  # noqa: F811
    import json
    from kb import generation, local_models, request_kinds as rk
    with make([MINE, OTHER], llm=True) as c:
        down = lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("down"))  # noqa: E731
        monkeypatch.setattr(generation, "chat", down)
        d = c.post("/console/api/ask", json={"question": "how long is an attachment upload stored in orbit notify?"}, headers=ME).json()
        line = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith('{"event":"kb_request"')][-1]
        assert d["reply"]["kind"] == "note" and line["outcome"] == "no_answer"
        assert c.get("/api/health").json()["requests"]["by_outcome"].get("no_answer", 0) >= 1
        monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [-5.0 for _ in texts])  # thin evidence: a retry is due
        r = c.post("/console/api/ask", json={"question": "what is the lumen scan upload limit?", "agentic": True, "new": True}, headers=ME)
        assert r.status_code == 200 and r.json()["reply"]["kind"] == "not_found"  # the finished first read, honestly
        monkeypatch.setattr(rk, "gather", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("graph.db")))
        r = c.post("/console/api/ask", json={"question": "how long is an attachment upload stored in orbit notify?", "new": True}, headers=ME)
        assert r.status_code == 200 and r.json()["reply"]


def test_typed_and_clicked_choices_are_one_path_and_an_ambiguous_reply_is_asked_again(make):  # noqa: F811
    from kb import conversation
    with make([MINE, OTHER], llm=True) as c:
        ask = lambda q, **kw: c.post("/console/api/ask", json={"question": q, **kw}, headers=ME).json()  # noqa: E731
        choices = ask("tell me about upload", new=True)["clarify"]["choices"]
        label = choices[0]["label"]
        clicked = ask(label)  # the page sends the chip's label
        ask("tell me about upload", new=True)
        typed = ask(label.lower())  # the person types the same name
        assert clicked["conversation"]["resolved"] and typed["conversation"]["resolved"]
        assert typed["reply"]["kind"] == clicked["reply"]["kind"] and typed["subject"] == clicked["subject"]
        talk = conversation.Conversations()
        two = {"question": "Which one?", "choices": [{"subject": "orbit-notify", "label": "Orbit Notify"},
                                                     {"subject": "orbit-billing", "label": "Orbit Billing"}]}
        talk.add("x", {"question": "what is the retry limit?", "clarify": two})
        assert len(conversation.resolve("orbit", talk.turns("x"))["ask_again"]["choices"]) == 2
