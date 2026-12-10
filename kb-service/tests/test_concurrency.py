"""Many requests at once: no SQLite handle is shared unsafely, no 5xx, and slow model calls overlap instead of queuing."""
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from kb import generation, local_models, web_map
from kb.service import Config, create_app, sign

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
KEY = "k"
PAGE = {"id": "1", "title": "Orbit Overview", "url": "https://x/wiki/1", "body": "Orbit sends notifications to people who subscribe to topics."}
QUESTIONS = ["uploaded files knowledge conversation", "which file reads uploaded files", "what changed about uploaded files", "uploaded conversation files"]


def build(tmp_path):
    from intelgraph.store import Store
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "know.py").write_text("def read_uploaded_files(conversation):\n    return conversation.files\n")
    s = Store(tmp_path / "graph.db")
    s.add_node("repo:ra", "repo", "ra", acl="code:ra", path=str(repo))
    s.add_node("file:ra:know.py", "file", "know.py", text="know.py uploaded files", acl="code:ra", repo="ra", source_file="know.py")
    s.add_node("code:ra:read", "function", "read_uploaded_files", text="read_uploaded_files", acl="code:ra", repo="ra", source_file="know.py", line=1)
    for i in range(300):  # enough rows that a lookup takes a moment
        s.add_node(f"git:ra:{i}", "commit", f"Knowledge: read uploaded files by conversation {i}", text="uploaded files conversation",
                   acl="code:ra", repo="ra", author="Dev One", date="2026-11-02")
        s.add_edge(f"git:ra:{i}", "file:ra:know.py", "touches")
    s.add_node("conf:1", "page", "Orbit Overview", text="Orbit Overview", acl="confluence:OPEN", page_id="1")
    s.commit()
    s.close()


@pytest.fixture
def app(tmp_path, monkeypatch):
    async def by_ids(ids, tok):
        await asyncio.sleep(0.05)
        return [PAGE] if "1" in ids else []

    async def search(q, n, tok):
        await asyncio.sleep(0.05)
        return {"pages": [PAGE]}

    def slow(query, texts):
        time.sleep(0.2)  # a model call
        return [5.0 for _ in texts]
    import kb.confluence_connector as cc
    monkeypatch.setattr(cc, "fetch_by_ids", by_ids)
    monkeypatch.setattr(cc, "fetch_pages", lambda q, max_pages, token_file: search(q, max_pages, token_file))
    monkeypatch.setattr(local_models, "cross_encode", slow)
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    monkeypatch.delenv("KB_LLM", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    build(tmp_path)
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "requirement-agent"}),
                  "KB_RATE_USER_PER_MIN": "0", "KB_RATE_AGENT_PER_MIN": "0"})
    return create_app(cfg)


def signed(n):
    body = json.dumps({"user": f"u{n}", "question": QUESTIONS[n % 4]}).encode()
    ts = str(int(time.time()))
    return {"content": body, "headers": {"X-Forwarded-Email": "sp@example", "X-KB-Timestamp": ts, "X-KB-Nonce": f"nonce{n:08d}",
                                         "X-KB-Signature": sign(KEY.encode(), ts, body, f"nonce{n:08d}")}}


async def run_all(app, n=12):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        t = time.perf_counter()
        calls = [c.post("/console/api/ask", json={"question": QUESTIONS[i % 4]}, headers=ME) for i in range(n)]
        calls += [c.post("/api/read", **signed(i)) for i in range(n)]
        out = await asyncio.gather(*calls, return_exceptions=True)
        return out, time.perf_counter() - t


def test_twelve_console_asks_and_twelve_signed_reads_at_once_give_no_5xx(app):
    out, _ = asyncio.run(run_all(app))
    bad = [o if isinstance(o, Exception) else (o.status_code, o.text[:120]) for o in out if isinstance(o, Exception) or o.status_code >= 500]
    assert not bad, bad
    assert all(o.status_code == 200 for o in out)


def test_concurrent_requests_overlap_their_model_calls(app):
    """One request takes about 0.3 s (page fetch + one 0.2 s model call); twelve at once must not take twelve times that."""
    async def one():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
            t = time.perf_counter()
            r = await c.post("/console/api/ask", json={"question": QUESTIONS[0]}, headers=ME)
            assert r.status_code == 200
            return time.perf_counter() - t
    single = asyncio.run(one())
    out, total = asyncio.run(run_all(app, 12))
    assert all(o.status_code == 200 for o in out)
    assert total < 12 * single + 1, (single, total)  # 24 requests; serial would be about 24 x single (half that leaves room for a slow CI machine)


def test_the_sentences_of_one_answer_are_judged_at_the_same_time(monkeypatch):
    from kb import grounding
    monkeypatch.setattr(generation, "chat", lambda system, user, max_tokens=400: time.sleep(0.3) or "SUPPORTED")
    sources = {"S1": "The job runs nightly. It keeps 5 receipts. It sends mail. It logs errors."}
    answer = "The job runs nightly [S1]. It keeps 5 receipts [S1]. It sends mail [S1]. It logs errors [S1]."
    t = time.perf_counter()
    claims = grounding.verify(answer, sources)
    took = time.perf_counter() - t
    assert len(claims) == 4 and all(c.supported for c in claims)
    assert took < 0.9, took  # four calls one after another would take 1.2 s
