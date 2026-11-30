"""KB console: the whole pipeline, step by step, for showing the team. Local model, lab knowledge base.

    cd demo/console && ../../.venv/bin/python server.py      -> http://127.0.0.1:8770
    (start first: clamd, and `ollama serve`)
    Databricks models: DATABRICKS_CONFIG_PROFILE=company KB_RERANKER=llm:databricks-qwen3-next-80b-a3b-instruct
                       KB_LLM=databricks:databricks-qwen3-next-80b-a3b-instruct ../../.venv/bin/python server.py

question -> intelgraph picks pages + keyword search (in parallel) -> live fetch (lab copy of Confluence)
-> scans -> ranked passages + evidence gate -> local LLM answer -> answer check -> what the agent ships.
Same AgentKBLayer the agents use; nothing here is a demo-only shortcut.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL = Path(os.environ.get("KB_EVAL_DIR", Path.home() / "Projects/kb-intelgraph-eval"))
LAB = EVAL / "lab/hw-kb-rag-lab"
sys.path[:0] = [str(HERE.parents[1] / "src"), str(EVAL / "pylib"), str(LAB / "lab"), str(Path.home() / "Projects/intelgraph/src")]
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
os.environ.setdefault("KB_VECTOR_DB", str(EVAL / "combo/vectors.db"))
os.environ.setdefault("KB_MODEL_THREADS", "3")
os.environ.setdefault("KB_POLICY_PATH", str(HERE.parents[1] / "data/zerotrust_policy.json"))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from confluence_sim import LocalConfluence  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402

from kb import agentic, generation  # noqa: E402
from kb.agent_kb_layer import AgentKBLayer  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402
from kb.confluence_search import collect_pages  # noqa: E402
from kb.intelgraph_fetch import graph_first  # noqa: E402
from kb.zerotrust.gateway import KBGateway  # noqa: E402
from kb.zerotrust.spiffe_id import parse_spiffe_id  # noqa: E402
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid  # noqa: E402
from intelgraph.locate import locate  # noqa: E402
from intelgraph.store import Store  # noqa: E402

CONF = LocalConfluence(LAB / "knowledge_base")
GRAPH = Store(EVAL / "combo/lab-full.db")
STEP: dict = {}  # what the fetch saw for the current question (single-user console)


def page(pid):
    p = CONF.pages[pid]
    return {"id": pid, "title": p.title, "url": None, "body": CONF.get_content(pid)["data"]["body"]["value"]}


async def search(q, n, _t):
    async def cql(c, limit): return CONF.search(c, limit)
    async def body(h): return page(h["content"]["id"])
    out = await collect_pages(q, n, cql, body)
    STEP["search"] = [p["title"] for p in out["pages"]]
    return out


async def by_ids(ids, _t):
    return [page(i) for i in ids if i in CONF.pages]


async def loc(q):
    found = locate(GRAPH, q)
    STEP["graph"] = [{"title": p["label"], "why": p["why"][:2]} for p in found["pages"][:3]]
    return found


TOK = generation.USAGE  # token totals across re-ranking and answering (Ollama or Databricks)
DOMAIN = "kb.vkatos.internal"
CA, KEY = generate_trust_bundle(DOMAIN)
AUDIT = HashChainLogger(HERE / "console-audit.jsonl")
LAYERS = {"graph": AgentKBLayer(KBGateway([CA], AUDIT), AUDIT, HERE / "tokens", fetch=graph_first(loc, by_ids, search)),
          "search": AgentKBLayer(KBGateway([CA], AUDIT), AUDIT, HERE / "tokens", fetch=search)}
def agent():  # SVIDs are short-lived by design: a fresh one per question
    return issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/requirement-agent"), CA, KEY)[0]
app = FastAPI(title="KB console")


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.get("/api/examples")
def examples():
    """Questions the team can try: answerable ones and ones the knowledge base cannot answer."""
    items = json.loads((EVAL / "heldout2.json").read_text())["items"]
    return [{"question": i["question"], "kind": i["kind"], "expect": (i["facts"] or [None])[0], "page": i["title"]} for i in items]


@app.post("/api/ask")
async def ask(req: dict):
    STEP.clear()
    before = dict(TOK)
    layer = LAYERS["search" if req.get("route") == "search" else "graph"]
    t0 = time.perf_counter()
    AGENT = agent()
    if req.get("agentic"):  # retry loop on thin evidence (kb.agentic); each pass is listed in the response
        ctx, passes = await agentic.read(layer, AGENT, "demo@example.com", req["question"])
    else:
        ctx = await layer.read(AGENT, "demo@example.com", req["question"])
        passes = [{"query": req["question"], "status": ctx.status, "reason": ctx.refusal_reason}]
    t1 = time.perf_counter()
    answer = await asyncio.to_thread(generation.generate_answer, req["question"],
                                     [(s.label, s.title, s.text) for s in ctx.sources]) if ctx.status == "ok" else ""
    t2 = time.perf_counter()
    g = await asyncio.to_thread(layer.guard, AGENT, answer, ctx)
    t3 = time.perf_counter()
    return {
        "route": req.get("route", "graph"), "graph_pages": STEP.get("graph", []), "search_pages": STEP.get("search", [])[:7],
        "withheld": [{"title": w["title"], "verdict": w["verdict"]} for w in ctx.withheld],
        "retrieval": {"status": ctx.status, "refusal": ctx.refusal_reason,
                      "sources": [{"label": s.label, "title": s.title, "relevance": s.relevance, "text": s.text} for s in ctx.sources]},
        "passes": passes,
        "draft": answer,
        "final": {"status": g.status, "answer": g.answer, "refusal": g.refusal_reason,
                  "claims": [{"text": c.text, "ok": c.supported, "why": c.reasons} for c in g.claims]},
        "ms": {"retrieve": round((t1 - t0) * 1000), "answer": round((t2 - t1) * 1000), "check": round((t3 - t2) * 1000)},
        "tokens": {"in": TOK["prompt"] - before["prompt"], "out": TOK["out"] - before["out"], "calls": TOK["calls"] - before["calls"]},
        "model": os.environ.get("KB_LLM", "").split(":", 1)[-1] or f"{generation.LLM_MODEL} (local)",
        "reranker": os.environ.get("KB_RERANKER", "").split(":", 1)[-1] or "MiniLM cross-encoder (local)",
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8770)
    uvicorn.run(app, host="127.0.0.1", port=ap.parse_args().port)
