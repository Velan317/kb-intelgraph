"""Live end-to-end run on the real Confluence site: graph picks pages, KB fetches them live, scans, ranks,
the hosted model answers, the guard checks. Usage: live.py <questions.json> <out.json> [--agentic]"""
import asyncio, json, os, sys, time
from pathlib import Path
HOME = Path.home(); O = HOME / "Projects/kb-intelgraph/eval/orbit"; R = HOME / "Projects/kb-intelgraph/kb-service"
sys.path[:0] = [str(R / "src"), str(HOME / "Projects/kb-intelgraph/intelgraph/src")]
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local"); os.environ.setdefault("KB_MODEL_THREADS", "2")
os.environ.setdefault("KB_POLICY_PATH", str(R / "data/zerotrust_policy.json")); os.environ.setdefault("KB_NONINTERACTIVE", "1")
from kb import generation
from kb.agent_kb_layer import AgentKBLayer
from kb.audit_log import HashChainLogger
from kb.confluence_connector import fetch_by_ids, fetch_pages
from kb.intelgraph_fetch import graph_first
from kb.zerotrust.gateway import KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid
from intelgraph.locate import locate
from intelgraph.store import Store

G = Store(O / "graph.db")
async def loc(q): return locate(G, q)
async def by_ids(ids, _t): return await fetch_by_ids(ids)            # the signed-in user's own grant
async def search(q, n, _t): return await fetch_pages(q, max_pages=n)
CA, KEY = generate_trust_bundle("kb.vkatos.internal")
AUDIT = HashChainLogger(O / "live-audit.jsonl")
layer = AgentKBLayer(KBGateway([CA], AUDIT), AUDIT, O / "tokens", fetch=graph_first(loc, by_ids, search))
agent = lambda: issue_leaf_svid(parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent"), CA, KEY)[0]

async def one(q, agentic):
    a = agent(); t = time.time(); before = dict(generation.USAGE); passes = 1
    if agentic:
        from kb import agentic as ag
        res = await ag.read(layer, a, "live-test", q["question"])
        ctx, passes = (res if isinstance(res, tuple) else (res, getattr(res, "passes", 1)))
        passes = passes if isinstance(passes, int) else len(passes)
    else:
        ctx = await layer.read(a, "live-test", q["question"])
    ans = await asyncio.to_thread(generation.generate_answer, q["question"], [(s.label, s.title, s.text) for s in ctx.sources]) if ctx.status == "ok" else ""
    g = await asyncio.to_thread(layer.guard, a, ans, ctx)
    final = (g.answer or "").lower()
    return {"id": q["id"], "status": g.status, "titles": list(dict.fromkeys(s.title for s in ctx.sources))[:4], "answer": g.answer,
            "right_page": bool(q.get("title")) and q["title"] in [s.title for s in ctx.sources],
            "correct": bool(q.get("facts")) and all(f.lower() in final for f in q["facts"]),
            "wrong_value": [w for w in q.get("wrong", []) if w.lower() in final], "refused": g.status == "refused" or ctx.status != "ok",
            "passes": passes, "secs": round(time.time() - t, 1), "tokens": generation.USAGE["prompt"] + generation.USAGE["out"] - before["prompt"] - before["out"]}

async def main():
    items = json.loads(Path(sys.argv[1]).read_text())["items"]; out = []
    for q in items:
        try: r = await one(q, "--agentic" in sys.argv)
        except Exception as exc: r = {"id": q["id"], "error": f"{type(exc).__name__}: {exc}"[:200]}
        out.append(r | {"kind": q.get("kind", "answerable")})
        print(json.dumps(r)[:420], flush=True)
    Path(sys.argv[2]).write_text(json.dumps(out, indent=1))
asyncio.run(main())
