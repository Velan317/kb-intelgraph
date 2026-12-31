"""Request id, the stdout log line, the audit link and the metrics endpoint (kb.obs)."""
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kb import obs, shared_read
from kb.service import Config, create_app, sign

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
KEY = "obs-key"
QUESTION = "When does the zanzibar quokka reconciliation window close on the marmalade cluster?"  # distinctive: must never reach the log line
BODY = "The zanzibar quokka reconciliation window closes at 04:10 UTC on the marmalade cluster."
PAGES = [{"id": "7", "title": "Marmalade Quokka Runbook", "url": "https://x/wiki/7", "body": BODY}]
TOKEN = {"access_token": "tok-sekrit-123", "token_type": "Bearer"}


async def fetch(question, max_pages, token_file):
    return {"pages": PAGES}


@pytest.fixture
def c(tmp_path, monkeypatch):
    shared_read.OWNERS.clear()
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(200, json={"email": "u1"})))
    monkeypatch.setenv("KB_ADMINS", "admin@x")
    obs.reset()
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "test-agent"})})
    with TestClient(create_app(cfg, fetch=fetch)) as client:
        client.data = tmp_path
        yield client


def read(c, rid=None):
    body, ts = json.dumps({"user": "u1", "question": QUESTION, "atlassian_token": TOKEN}).encode(), str(int(time.time()))
    h = {"X-Forwarded-Email": "sp@example", "X-KB-Timestamp": ts, "X-KB-Signature": sign(KEY.encode(), ts, body),
         "X-KB-Nonce": f"n{time.time_ns()}"[:40]}
    h["X-KB-Signature"] = sign(KEY.encode(), ts, body, h["X-KB-Nonce"])
    return c.post("/api/read", content=body, headers=h | ({"X-Request-Id": rid} if rid else {}))


def lines(out: str) -> list[dict]:
    return [json.loads(x) for x in out.splitlines() if x.startswith('{"event":"kb_request"')]


def test_one_id_ties_response_log_line_and_audit_and_no_text_is_logged(c, capsys):
    r = read(c, rid="support-ticket-42")
    d = r.json()
    rid = d["request_id"]  # always our own id; the caller's is logged beside it, never used as ours (two callers could share it)
    assert r.status_code == 200 and rid == r.headers["x-request-id"] != "support-ticket-42" and len(rid) == 32
    assert {s["stage"] for s in d["trace"]["stages"]} >= {"access", "read"} and d["trace"]["ms"] >= 0
    out = capsys.readouterr().out
    [line] = lines(out)
    assert line["request_id"] == rid and line["client_request_id"] == "support-ticket-42" and line["outcome"] == "answered" and line["agent"] == "test-agent"
    assert line["sources"] == 1 and len(line["user_hash"]) == 16
    for secret in ("zanzibar", "quokka", "marmalade", "Marmalade Quokka Runbook", "04:10", "https://x/wiki", "tok-sekrit", "u1"):
        assert secret not in json.dumps(line), secret
    audit = [json.loads(x)["event"] for f in c.data.glob("audit-*.jsonl") for x in f.read_text().splitlines()]
    assert any(e.get("request") == rid and e.get("event") == "kb_layer_read" for e in audit)
    assert read(c, rid="support-ticket-42").json()["request_id"] != rid  # the same caller id twice: two ids


def test_an_unsafe_caller_id_is_replaced(c, capsys):
    r = read(c, rid="bad id\nwith spaces")
    assert r.status_code == 200 and r.headers["x-request-id"] == r.json()["request_id"] != "bad id\nwith spaces"


def test_console_answer_carries_id_and_trace(c, capsys):
    r = c.post("/console/api/ask", json={"question": QUESTION}, headers={"X-Forwarded-Email": "me@x", "X-KB-Console": "1"})
    d = r.json()
    assert r.status_code == 200 and d["request_id"] == r.headers["x-request-id"] and d["trace"]["stages"]
    [line] = lines(capsys.readouterr().out)
    assert line["request_id"] == d["request_id"] and "zanzibar" not in json.dumps(line) and len(line["caller"]) == 16


def test_metrics_need_an_admin_or_a_signed_agent_and_health_shows_the_counts(c):
    read(c)
    c.post("/api/read", content=b"{}", headers={"X-Forwarded-Email": "nobody@x"})  # refused: counted as refused
    assert c.get("/api/metrics", headers={"X-Forwarded-Email": "me@x"}).status_code == 403
    m = c.get("/api/metrics", headers={"X-Forwarded-Email": "admin@x"})
    assert m.status_code == 200 and 'kb_requests_total{route="/api/read",outcome="answered"} 1' in m.text
    assert 'outcome="refused"} 1' in m.text and 'kb_request_seconds_bucket{le="+Inf"} 2' in m.text
    ts = str(int(time.time()))
    signed = c.get("/api/metrics", headers={"X-Forwarded-Email": "sp@example", "X-KB-Timestamp": ts, "X-KB-Signature": sign(KEY.encode(), ts, b"")})
    assert signed.status_code == 200
    h = c.get("/api/health").json()["requests"]
    assert h["total"] == 2 and h["by_outcome"] == {"answered": 1, "refused": 1} and h["p50_ms"] is not None


def test_quantile_reads_bucket_upper_bounds():
    assert obs._quantile([0] * 11, 0.5) is None
    assert obs._quantile([1, 0, 3, 0, 0, 0, 0, 0, 0, 0, 0], 0.5) == 500  # 3 of 4 under 0.5 s
    assert obs._quantile([0] * 10 + [5], 0.95) is None  # all above the last bucket
