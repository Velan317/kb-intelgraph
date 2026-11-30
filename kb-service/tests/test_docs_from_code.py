"""Docs from code: a line survives only if the code states it; an audit finding only if its evidence is real."""
from kb import docs_from_code, generation

CODE = 'ESCALATE_AFTER_SECONDS = 240  # wait before the next channel\nESCALATION_CHANNELS = ("push", "sms", "voice")\n'


def test_document_keeps_what_the_code_states_and_drops_the_rest(tmp_path, monkeypatch):
    f = tmp_path / "escalation.py"
    f.write_text(CODE)
    draft = ("## Settings\n- `ESCALATE_AFTER_SECONDS` is 240 [S1].\n- Escalation waits 600 seconds [S1].\n"
             "## History\n- The team chose this in 2019 [S1].\n")

    def chat(system, user, max_tokens=400):
        if "fact-checker" in system:  # the judge: say yes to everything, so only the literal check can remove a line
            return "SUPPORTED"
        return draft
    monkeypatch.setattr(generation, "chat", chat)
    out = docs_from_code.document([f], "Escalation")
    assert "240" in out["markdown"] and "600" not in out["markdown"] and "2019" not in out["markdown"]
    assert "## History" not in out["markdown"]  # a heading with no surviving line goes too
    assert out["kept"] == 1 and len(out["removed"]) == 2


def test_audit_drops_findings_whose_evidence_is_not_real(tmp_path, monkeypatch):
    f = tmp_path / "escalation.py"
    f.write_text(CODE)
    reply = ('[{"page_says": "we said 10 min wait", "code_says": "240 seconds", "code_quote": "ESCALATE_AFTER_SECONDS = 240"},'
             ' {"page_says": "we said 10 min wait", "code_says": "x", "code_quote": "ESCALATE_AFTER_SECONDS = 999"},'
             ' {"page_says": "never written on the page", "code_says": "x", "code_quote": "ESCALATE_AFTER_SECONDS = 240"}]')
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: reply)
    got = docs_from_code.audit("ok so we said 10 min wait then next channel", [f])
    assert [g["code_says"] for g in got] == ["240 seconds"]


def test_audit_reads_through_markdown_escapes_skips_questions_and_asks_in_small_batches(tmp_path, monkeypatch):
    f = tmp_path / "escalation.py"
    f.write_text(CODE)
    page = ("after last channel -\\> nothing happens, we just log it\n\n- Who gets told at the end? The account manager?\n"
            + "".join(f"\n{i}\\. filler statement number {i} here.\n" for i in range(docs_from_code.AUDIT_BATCH)))
    asked = []

    def chat(system, user, max_tokens=400):
        asked.append(user.split("STATEMENTS:\n")[1])
        if len(asked) > 1:
            return "none of these"  # not JSON: that batch contributes nothing, and nothing breaks
        return ('[{"page_says": "after last channel -> nothing happens", "code_says": "x", "code_quote": "ESCALATE_AFTER_SECONDS = 240"},'
                ' {"page_says": "Who gets told at the end?", "code_says": "x", "code_quote": "ESCALATE_AFTER_SECONDS = 240"}]')
    monkeypatch.setattr(generation, "chat", chat)
    got = docs_from_code.audit(page, [f])
    assert [g["page_says"] for g in got] == ["after last channel -> nothing happens"]  # the question is never a finding
    assert len(asked) == 2 and "account manager" not in "".join(asked)  # nor is it ever sent
    assert asked[0].startswith("1. after last channel -> nothing happens")
