"""Console feedback on an answer: one per answer, same gating as ask, audit chain intact."""
import json

from fastapi.testclient import TestClient

from kb.audit_log import HashChainLogger
from kb.service import Config, create_app

PAGES = [{"id": "1", "title": "Ledger Reconciliation Service", "url": "https://x/wiki/1",
          "body": "The ledger reconciliation job runs nightly at 02:00 UTC and writes mismatches to the recon_exceptions table."}]
ME, OTHER = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}, {"X-Forwarded-Email": "other@x", "X-KB-Console": "1"}


async def fetch(question, max_pages, token_file):
    return {"pages": PAGES}


def app(tmp_path):
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "requirement-agent"})})
    return TestClient(create_app(cfg, fetch=fetch))


def events(tmp_path):
    (path,) = tmp_path.glob("audit-*.jsonl")
    HashChainLogger(path).verify()  # the chain still verifies
    return [json.loads(line)["event"] for line in path.read_text().splitlines()]


def names(tmp_path):
    return [e.get("event") for e in events(tmp_path)]


def ask(c):
    return c.post("/console/api/ask", json={"question": "ledger reconciliation"}, headers=ME).json()["answer_id"]


def test_feedback_is_recorded_once_and_linked_to_the_ask(tmp_path):
    with app(tmp_path) as c:
        aid = ask(c)
        r = c.post("/console/api/feedback", json={"answer_id": aid, "verdict": "wrong", "comment": " 02:00 is old "}, headers=ME)
        assert r.status_code == 200
        assert c.post("/console/api/feedback", json={"answer_id": aid, "verdict": "correct"}, headers=ME).status_code == 409
    log = events(tmp_path)
    asked = next(e for e in log if e.get("event") == "kb_console_ask")
    fb = [e for e in log if e.get("event") == "kb_console_feedback"]
    assert len(fb) == 1 and asked["answer"] == fb[0]["answer"] == aid
    assert fb[0]["verdict"] == "wrong" and fb[0]["comment"] == "02:00 is old"
    assert fb[0]["sources"] == ["Ledger Reconciliation Service"]
    assert fb[0]["caller"] == asked["caller"] and "me@x" not in json.dumps(log)  # hashed, never the identity


def test_feedback_needs_identity_header_and_ownership(tmp_path):
    with app(tmp_path) as c:
        aid = ask(c)
        body = {"answer_id": aid, "verdict": "correct"}
        assert c.post("/console/api/feedback", json=body, headers={"X-Forwarded-Email": "me@x"}).status_code == 403
        assert c.post("/console/api/feedback", json=body, headers={"X-KB-Console": "1"}).status_code == 401
        assert c.post("/console/api/feedback", json=body, headers=OTHER).status_code == 404  # someone else's answer
        assert c.post("/console/api/feedback", json={**body, "answer_id": "0" * 16}, headers=ME).status_code == 404
    assert "kb_console_feedback" not in names(tmp_path)


def test_feedback_rejects_malformed_and_oversized_input(tmp_path):
    with app(tmp_path) as c:
        aid = ask(c)
        bad = [{"answer_id": aid, "verdict": "meh"}, {"answer_id": aid}, {"verdict": "wrong"}, {"answer_id": "../x", "verdict": "wrong"},
               {"answer_id": aid, "verdict": "wrong", "comment": "x" * 501}, {"answer_id": aid, "verdict": "wrong", "comment": 5},
               {"answer_id": aid, "verdict": "wrong", "comment": "a\nb"}, [1, 2]]
        for b in bad:
            assert c.post("/console/api/feedback", json=b, headers=ME).status_code == 400, b
        assert c.post("/console/api/feedback", content=b"not json", headers=ME).status_code == 400
        big = {"answer_id": aid, "verdict": "wrong", "comment": "ok", "pad": "x" * 5000}
        assert c.post("/console/api/feedback", json=big, headers=ME).status_code == 400
        assert c.post("/console/api/feedback", json={"answer_id": aid, "verdict": "wrong", "comment": "x" * 500}, headers=ME).status_code == 200
    assert names(tmp_path).count("kb_console_feedback") == 1
