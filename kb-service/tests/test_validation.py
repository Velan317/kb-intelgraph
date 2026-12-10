"""Request fields are checked before any work: the console and the signed /api/read."""
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb.service import Config, create_app, sign

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
KEY = "k"
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
PAGES = [{"id": "1", "title": "Ledger Job", "url": "https://x/wiki/1", "body": "The ledger job runs nightly at 02:00 UTC."}]
CALLS = []


async def fetch(question, max_pages, token_file):
    CALLS.append(question)
    return {"pages": PAGES}


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_LLM", raising=False)
    CALLS.clear()
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "requirement-agent"}),
                  "KB_RATE_USER_PER_MIN": "0"})
    return TestClient(create_app(cfg, fetch=fetch))


@pytest.mark.parametrize("body", [
    {"question": ["a", "b"]}, {"question": 5}, {}, {"question": None}, {"question": ""}, {"question": "x" * 2001},
    {"question": "How many retries?", "previous": {"x": 1}}, {"question": "How many retries?", "previous": 7},
    {"question": "How many retries?", "previous": "y" * 2001},
    {"question": "retry\u0000 policy"}, {"question": "retry\u0007 policy\u001b[31m"}, {"question": "ok", "previous": "a\u0000b"},
    {"question": "?!?!...,,,"}, {"question": "   \n  --  "}, {"question": "How many retries?", "agentic": "yes"}, [1, 2], "text",
])
def test_console_refuses_bad_fields_with_400_before_any_work(c, body):
    r = c.post("/console/api/ask", json=body, headers=ME)
    assert r.status_code == 400, r.text
    assert CALLS == []  # no page fetch, no model call


def test_console_says_what_to_do_for_a_question_without_words(c):
    assert c.post("/console/api/ask", json={"question": "?!?!...,,,"}, headers=ME).json()["detail"] == "ask a question in words"


def test_console_still_takes_newlines_a_follow_up_and_digits(c):
    for body in ({"question": "How many retries?\n\nAlso:\n- delivery"}, {"question": "42"}, {"question": "and how long?", "previous": "How many retries?"}):
        assert c.post("/console/api/ask", json=body, headers=ME).status_code == 200


def call(c, payload):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    return c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp@example", "X-KB-Timestamp": ts, "X-KB-Signature": sign(KEY.encode(), ts, body)})


@pytest.mark.parametrize("payload", [
    {"user": 5, "question": "q"}, {"user": ["u"], "question": "q"}, {"user": "", "question": "q"}, {"user": "u", "question": ["a"]},
    {"user": "u", "question": "q", "previous": {"x": 1}}, {"user": "u", "question": "q", "agentic": "yes"},
    {"user": "u", "question": "q", "files": "nope"}, {"user": "u", "question": "q", "files": [{"name": 5, "data_b64": "QQ=="}]},
    {"user": "u", "question": "q", "files": [{"name": "a.txt", "data_b64": 5}]}, {"user": "u", "question": "q", "files": ["x"]},
    {"user": "u", "question": "q\u0000"}, {"user": "u\u0000", "question": "q"}, [1],
])
def test_read_refuses_bad_fields_with_400_json(c, payload):
    r = call(c, payload)
    assert r.status_code == 400 and "detail" in r.json()
    assert CALLS == []


def test_read_still_accepts_a_good_request(c):
    assert call(c, {"user": "u", "question": "ledger job", "previous": "earlier", "agentic": False, "files": []}).status_code == 200
