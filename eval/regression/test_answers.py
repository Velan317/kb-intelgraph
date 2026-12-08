"""Answer regression check for CI: fixed questions through the real signed read path, no model, no network.

Pages: the fictional sample pages, served from the file KB_DEMO_PAGES points at (the local demo's path).
Embeddings: KB_EMBEDDING_BACKEND=hash. The one thing replaced is the cross-encoder re-ranker, which
would download a model: a word-overlap score stands in for it (see overlap_logits). So this proves
fetch, scans, chunking, hashed-vector + keyword retrieval, the evidence gate, the signed API and the
context seal still work end to end and still route each question to its page or refuse it. It does
NOT measure the real re-ranker, the real embeddings, or any model-written answer.
Run from kb-service:  python -m pytest -q -c pytest.ini ../eval/regression/test_answers.py
"""
import json
import math
import re
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "kb-service/src"), str(ROOT / "intelgraph/src")]
from kb import local_models  # noqa: E402
from kb.service import Config, create_app, sign  # noqa: E402

CASES = json.loads((Path(__file__).with_name("questions.json")).read_text())
KEY = "regression-key"
WORDS = re.compile(r"[a-z0-9]{4,}")
STOP = {"what", "which", "that", "this", "does", "with", "have", "from", "will", "before", "much", "many", "long", "their", "than", "give"}


def overlap_logits(query, passages):
    """Stand-in for the cross-encoder: the share of the question's words (first 5 letters), weighted by how rare
    each is among the candidate passages, found in the passage; scaled to a logit."""
    stems = [{w[:5] for w in WORDS.findall(p.lower())} for p in passages]
    q = {w[:5] for w in WORDS.findall(query.lower()) if w not in STOP}
    weight = {w: math.log(1 + len(passages) / max(1, sum(w in st for st in stems))) for w in q}
    total = sum(weight.values()) or 1.0
    return [12.0 * sum(weight[w] for w in q & st) / total - 6.0 for st in stems]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    for k, v in {"KB_DEMO_PAGES": str(ROOT / "eval/orbit/pages.json"), "KB_EMBEDDING_BACKEND": "hash",
                 "KB_POLICY_PATH": str(ROOT / "kb-service/data/zerotrust_policy.json"), "KB_NONINTERACTIVE": "1"}.items():
        mp.setenv(k, v)
    mp.delenv("DATABRICKS_APP_NAME", raising=False)
    mp.delenv("KB_LLM", raising=False)
    mp.delenv("KB_RERANKER", raising=False)
    mp.setattr(local_models, "cross_encode", overlap_logits)
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(tmp_path_factory.mktemp("kb")),
                  "KB_AGENT_PRINCIPALS": json.dumps({"sp-req@example": "requirement-agent"})})
    with TestClient(create_app(cfg)) as c:
        yield c
    mp.undo()


def read(c, question):
    body, ts = json.dumps({"user": "regression-user", "question": question}).encode(), str(int(time.time()))
    r = c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp-req@example", "X-KB-Timestamp": ts,
                                                   "X-KB-Signature": sign(KEY.encode(), ts, body, "")})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("case", CASES["answerable"], ids=lambda c: c["title"])
def test_answerable_question_returns_its_page(client, case):
    out = read(client, case["question"])
    ctx = out["context"]
    assert ctx["status"] == "ok", ctx["refusal_reason"]
    assert case["title"] in {s["title"] for s in ctx["sources"]}
    assert out["context_sig"]


@pytest.mark.parametrize("case", CASES["unanswerable"], ids=lambda c: c["question"][:40])
def test_unanswerable_question_is_refused(client, case):
    ctx = read(client, case["question"])["context"]
    assert ctx["status"] == "refused" and not ctx["sources"]
