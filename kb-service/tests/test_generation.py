"""The answer prompt: what the model is told and shown (the guard that checks its output is tests/test_grounding.py)."""
from kb import generation


def test_answer_prompt_forbids_remarks_about_sources_and_shows_each_passage_under_its_title(monkeypatch):
    seen = {}
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: seen.update(system=system, user=user) or "x [S1].")
    assert generation.generate_answer("Which kinds may skip the hold?", [("S1", "Quiet Hours", "Email is exempt.")]) == "x [S1]."
    assert "never talk about the sources themselves" in seen["system"] and "give the specific items or value" in seen["system"]
    assert "[S1] (from: Quiet Hours)\nEmail is exempt." in seen["user"] and "QUESTION: Which kinds may skip the hold?" in seen["user"]


def test_a_pages_own_citation_marks_are_not_shown_to_the_model():
    shown = generation.format_sources([("S2", "Escalation (generated from code)", "- at most 3 per hour \\[S1\\].\n- duty contact is notified [S1].")])
    assert shown == "[S2] (from: Escalation (generated from code))\n- at most 3 per hour.\n- duty contact is notified."
