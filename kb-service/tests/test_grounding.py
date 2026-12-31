from kb import grounding
from kb.grounding import check_claim, enforce, evidence_gate, extract_anchors, split_claims

SOURCES = {
    "S1": "Retries use `Idempotency-Key` checked in Redis. Refunds go through POST /payment/refund/initiate. "
    "Quotes are cached with a 3-minute TTL in the fare_quote_audit flow.",
    "S2": "If Gupshup times out, the SMS worker re-routes the payload to Twilio.",
}


def _judge(answer: bool):
    return lambda claim, source: answer


def test_citation_after_full_stop_stays_with_its_sentence():
    claims = split_claims("Refunds use an endpoint. [S1] Failover goes to Twilio [S2].")
    assert claims == ["Refunds use an endpoint [S1].", "Failover goes to Twilio [S2]."]


def test_anchors_catch_numbers_endpoints_and_identifiers():
    anchors = extract_anchors("POST /payment/refund/initiate uses Idempotency-Key and createRefund for 3 tries [S1].")
    assert {"/payment/refund/initiate", "Idempotency-Key", "createRefund", "3", "POST"} <= set(anchors)
    assert "S1" not in anchors


def test_fabricated_number_fails_even_if_judge_approves(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    check = check_claim("Quotes are cached for 5 minutes [S1].", SOURCES)
    assert not check.supported and check.missing_anchors == ["5"]


def test_fabricated_vendor_fails_on_wrong_citation(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    c = check_claim("Gupshup failover goes to Twilio [S1].", SOURCES)  # the fact is in S2, not S1: kept, with the citation it lacked
    assert c.supported and c.citations == ["S1", "S2"]
    assert not check_claim("Gupshup failover goes to Kaleyra [S1].", SOURCES).supported  # a vendor in no passage still fails
    assert check_claim("Gupshup failover goes to Twilio [S2].", SOURCES).supported


def test_uncited_claim_and_judge_rejection_both_fail(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(False))
    assert "no valid citation" in check_claim("Refunds are instant.", SOURCES).reasons
    assert any("judge" in r for r in check_claim("Refunds use Redis [S1].", SOURCES).reasons)


def test_enforce_removes_unsupported_and_refuses_when_nothing_survives(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    partial = enforce("Retries use Idempotency-Key in Redis [S1]. Refund limit is 5000 INR per day [S1].", SOURCES)
    assert partial.status == "partial" and "5000" not in partial.answer and "Idempotency-Key" in partial.answer
    refused = enforce("WhatsApp messages are sent via Twilio [S1].", SOURCES)  # WhatsApp not in S1
    assert refused.status == "refused"
    assert enforce("INSUFFICIENT_EVIDENCE", SOURCES).status == "refused"


def test_disclaimer_sentence_is_allowed_but_cannot_carry_a_claim(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    ok = check_claim("The sources do not specify a WhatsApp vendor.", SOURCES)
    assert ok.supported  # no literal asserted
    sneaky = check_claim("The sources do not specify it, but it is likely Twilio.", SOURCES)
    assert not sneaky.supported  # carries an uncited name


def test_evidence_gate_threshold():
    assert evidence_gate(0.94) and not evidence_gate(0.03)


def test_uncited_true_sentence_is_rescued_only_by_a_source_that_contains_it(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    rescued = check_claim("If Gupshup times out, payloads go to Twilio.", SOURCES)
    assert rescued.supported and rescued.auto_cited and rescued.citations == ["S2"] and rescued.text.endswith("[S2].")
    invented = check_claim("If Gupshup times out, payloads go to Infobip.", SOURCES)  # Infobip in no source
    assert not invented.supported and "no valid citation" in invented.reasons


def test_rescue_uses_the_relevance_judge_when_the_request_names_a_subject(monkeypatch):
    monkeypatch.setattr(grounding, "_judge", lambda claim, text, request: (True, False))  # true, but off the question
    c = check_claim("If Gupshup times out, payloads go to Twilio.", SOURCES, "how does orbit retry", subject=("orbit",))
    assert not c.supported and not c.auto_cited and any(grounding.NOT_ANSWER in r for r in c.reasons)
    monkeypatch.setattr(grounding, "_judge", lambda claim, text, request: (True, True))
    assert check_claim("If Gupshup times out, payloads go to Twilio.", SOURCES, "how does orbit retry", subject=("orbit",)).auto_cited


def test_judge_is_not_called_once_a_literal_is_missing(monkeypatch):
    calls = []
    monkeypatch.setattr(grounding, "_entailed", lambda c, s: calls.append(c) or True)
    assert not check_claim("Quotes are cached for 5 minutes [S1].", SOURCES).supported
    assert calls == []  # no tokens spent on a sentence that has already failed



def test_terms_from_the_question_need_not_be_verbatim_in_the_source(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    claim = "For the LLD, refunds go through POST /payment/refund/initiate [S1]."
    assert check_claim(claim, SOURCES).missing_anchors == ["LLD"]  # the user's word, in no source
    assert check_claim(claim, SOURCES, question="Which refund endpoint should the LLD use?").supported
    made_up = check_claim("Refunds are retried 5 times via POST /payment/refund/initiate [S1].", SOURCES,
                          question="Are refunds retried 15 times?")
    assert made_up.missing_anchors == ["5"]  # a number is excused only when the question says that exact number


def test_a_name_from_the_cited_pages_title_counts_but_a_number_or_another_pages_title_does_not(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", _judge(True))
    src = {"S1": "If the queue is still growing 45 minutes after the page, escalate to the lead.", "S2": "Refunds settle in 3 days."}
    titles = {"S1": "Runbook: Dead-Letter Queue Alerts 1.7", "S2": "Refund Service"}
    claim = "Escalate if the dead-letter queue is still growing 45 minutes after the page [S1]."
    assert check_claim(claim, src).missing_anchors == ["dead-letter"]  # the passage alone never names its subject
    assert check_claim(claim, src, titles=titles).supported  # the model was shown the title; the name is the page's own
    assert enforce(claim, src, titles=titles).status == "answered"
    assert check_claim("Escalate the dead-letter queue after 7 minutes [S1].", src, titles=titles).missing_anchors == ["7"]
    assert check_claim("The dead-letter queue settles in 3 days [S2].", src, titles=titles).missing_anchors == ["dead-letter"]


def test_judge_reads_the_passage_under_its_title_when_titles_are_given(monkeypatch):
    seen = []
    monkeypatch.setattr(grounding, "_entailed", lambda claim, source: seen.append(source) or True)
    check_claim("Refunds settle in 3 days [S2].", {"S2": "Refunds settle in 3 days."}, titles={"S2": "Refund Service"})
    check_claim("Refunds settle in 3 days [S2].", {"S2": "Refunds settle in 3 days."})
    assert seen == ["(from: Refund Service)\nRefunds settle in 3 days.", "Refunds settle in 3 days."]


def test_remarks_about_the_sources_are_removed_and_the_fact_beside_them_is_kept(monkeypatch):
    monkeypatch.setattr(grounding, "_entailed", lambda claim, source: "contradicts" not in claim)
    src = {"S1": "A recipient may receive at most 3 escalations per hour.", "S2": "Update: there is a limit, it is 10 per hour."}
    out = enforce("A recipient may receive at most 3 escalations per hour [S1]. This contradicts [S2], but [S1] is the "
                  "code-generated source [S1].", src)
    assert out.status == "partial" and out.answer == "A recipient may receive at most 3 escalations per hour [S1]."
    lost = enforce("At most 3 escalations per hour according to the code-generated source [S1].", src)
    assert lost.status == "refused"  # why the answer prompt forbids such remarks: one inside the fact's sentence costs the fact


def test_a_number_must_match_as_a_whole_number(monkeypatch):
    monkeypatch.setattr(grounding.generation, "chat", lambda system, user, max_tokens=400: "SUPPORTED")  # judge says yes: only the literal check can fail
    src = {"S1": "Escalate to the platform lead 45 minutes after the page. The wait is 240 seconds; version 1.4."}
    assert check_claim("Escalate after 45 minutes [S1].", src).supported
    assert check_claim("The release is 1.4 [S1].", src).supported
    for made_up in ("Escalate after 4 minutes [S1].", "The wait is 24 seconds [S1].", "The wait is 40 seconds [S1]."):
        assert not check_claim(made_up, src).supported, made_up


def test_a_sentence_drawing_on_two_passages_but_citing_one_is_kept_with_both_citations(monkeypatch):
    seen = []
    monkeypatch.setattr(grounding.generation, "chat", lambda system, user, max_tokens=5: seen.append(user) or "SUPPORTED")
    src = {"S1": "The wait is capped at 480 seconds.", "S2": "Receipts expire after 30 days.", "S3": "cap retry wait at 8 minutes"}
    c = grounding.check_claim("The longest wait is 480 seconds, which is 8 minutes [S1].", src)
    assert c.supported and c.citations == ["S1", "S3"] and c.text.endswith("[S1][S3].")
    assert "480 seconds" in seen[0] and "8 minutes" in seen[0] and "30 days" not in seen[0]  # the judge read both, and only those
    # a number in no retrieved passage still fails, with no judge call
    seen.clear()
    assert not grounding.check_claim("The longest wait is 9 minutes [S1].", src).supported and not seen
    # a passage that is not about the subject cannot lend its literal
    assert not grounding.check_claim("The longest wait is 480 seconds, which is 8 minutes [S1].", src, subject=("orbit",), off_subject={"S3"}).supported


def test_judge_rejection_gets_one_retry_with_the_closest_uncited_passage(monkeypatch):
    calls = []
    def chat(system, user, max_tokens=5):
        calls.append(user)
        return "SUPPORTED" if "capped the retry wait" in user else "NOT_SUPPORTED"
    monkeypatch.setattr(grounding.generation, "chat", chat)
    src = {"S1": "See ticket KAN-181 for the history.", "S2": "Quiet hours run overnight.", "S3": "KAN-181 capped the retry wait."}
    c = grounding.check_claim("The retry wait was capped under ticket KAN-181 [S1].", src)
    assert c.supported and c.citations == ["S1", "S3"] and len(calls) == 2
    calls.clear()
    c = grounding.check_claim("The retry wait was capped under ticket KAN-181 [S1].", {"S1": src["S1"], "S2": "KAN-181 is about quiet hours."})
    assert not c.supported and c.citations == ["S1"] and len(calls) == 2  # still rejected: removed as before


def test_a_clock_time_is_stated_in_any_of_its_forms_and_nothing_else_loosens():
    from kb.grounding import _normalize, _stated, extract_anchors
    assert extract_anchors("Quiet hours end at 7:00 [S1].") == ["7:00"]
    for src in ("QUIET_END = time(7, 0)", "quiet hours end at 07:00", "ends 7:00"):
        assert _stated("7:00", _normalize(src))
    assert not _stated("7:00", _normalize("time(17, 0)")) and not _stated("7:30", _normalize("time(7, 0)"))
    assert not _stated("4", _normalize("45 seconds"))  # whole numbers still whole
