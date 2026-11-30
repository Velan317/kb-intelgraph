import pytest

from orbit.templates import TemplateError, render


def test_render_fills_variables_and_rejects_missing_ones():
    assert render("Hello {{first_name}}", {"first_name": "Asha"}) == "Hello Asha"
    with pytest.raises(TemplateError):
        render("Hello {{first_name}}", {})


def test_retry_doubles_then_gives_up():
    from orbit.retry import delay_before_attempt
    assert [delay_before_attempt(n) for n in (2, 3, 4, 5)] == [30, 60, 120, 240]
    assert delay_before_attempt(6) is None


def test_token_bucket_allows_burst_then_refills():
    from orbit.ratelimit import TokenBucket
    clock = [0.0]
    b = TokenBucket(now=lambda: clock[0])
    assert sum(b.allow() for _ in range(25)) == 20
    clock[0] += 1  # one second at 120/min = 2 tokens
    assert sum(b.allow() for _ in range(5)) == 2


def test_quiet_hours_hold_sms_but_not_email_or_urgent():
    from datetime import time
    from orbit.quiet_hours import held
    assert held("sms", time(22, 0)) and held("push", time(6, 59)) and not held("sms", time(7, 0))
    assert not held("email", time(23, 0)) and not held("sms", time(23, 0), "urgent")


def test_webhook_signature_and_age():
    import hashlib, hmac
    from orbit.webhooks import verify
    sig = hmac.new(b"k", b"100.body", hashlib.sha256).hexdigest()
    assert verify(b"k", b"body", sig, 100, now=lambda: 150)
    assert not verify(b"k", b"body", sig, 100, now=lambda: 400)
    assert not verify(b"other", b"body", sig, 100, now=lambda: 150)


def test_same_idempotency_key_sends_once():
    from orbit.dispatcher import dispatch
    sent = []
    send = lambda body: sent.append(body) or len(sent)
    a = dispatch("t1", "Hi {{n}}", {"n": "A"}, send, idempotency_key="k1")
    b = dispatch("t1", "Hi {{n}}", {"n": "A"}, send, idempotency_key="k1")
    assert a == b and len(sent) == 1


def test_retry_wait_is_capped(monkeypatch):
    import orbit.retry as r
    monkeypatch.setattr(r, "RETRY_MAX_ATTEMPTS", 10)
    assert r.delay_before_attempt(9) == 480


def test_retention_periods_and_legal_hold():
    from datetime import datetime, timedelta
    from orbit.retention import expired
    now = datetime(2026, 11, 1)
    assert expired("message_body", now - timedelta(hours=73), now) and not expired("delivery_log", now - timedelta(days=34), now)
    assert not expired("message_body", now - timedelta(days=9), now, legal_hold=True)


def test_escalation_order_wait_and_hourly_limit():
    from orbit.escalation import next_step
    assert next_step("push", 239, 0) is None
    assert next_step("push", 240, 0).channel == "sms" and next_step("sms", 240, 0).channel == "voice"
    assert next_step("voice", 240, 0).notify_duty_contact
    assert next_step("push", 240, 3) is None
    assert next_step("sms", 240, 0, priority="normal").channel is None
