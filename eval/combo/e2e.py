"""Full pipeline on the held-out set: retrieval -> local LLM answer -> answer guard (per-sentence check).
Records the final status, whether the guarded answer carries the fact, and LLM tokens per question.
usage: e2e.py kb|full"""
import asyncio, json, os, re, sys, time
from pathlib import Path
S = Path(__file__).resolve().parents[1]; LAB = S / "lab/hw-kb-rag-lab"
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
os.environ.setdefault("KB_POLICY_PATH", str(Path.home() / "Projects/kb-intelgraph/kb-service/data/zerotrust_policy.json"))
sys.path[:0] = [str(S / "pylib"), str(Path.home() / "Projects/kb-intelgraph/kb-service/src"), str(LAB / "lab"), str(Path.home() / "Projects/kb-intelgraph/intelgraph/src")]
import httpx
from confluence_sim import LocalConfluence
from kb import generation
from kb.agent_kb_layer import AgentKBLayer
from kb.audit_log import HashChainLogger
from kb.confluence_search import collect_pages
from kb.intelgraph_fetch import graph_first
from kb.zerotrust.gateway import KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid
from intelgraph.store import Store
from intelgraph.locate import locate

TOK = generation.USAGE  # token totals kept by generation.chat (Ollama or Databricks)

mode = sys.argv[1]
CONF = LocalConfluence(LAB / "knowledge_base")
def page(pid):
    p = CONF.pages[pid]; return {"id": pid, "title": p.title, "url": None, "body": CONF.get_content(pid)["data"]["body"]["value"]}
async def search(q, n, _t):
    async def cql(c, limit): return CONF.search(c, limit)
    async def body(h): return page(h["content"]["id"])
    return await collect_pages(q, n, cql, body)
async def by_ids(ids, _t): return [page(i) for i in ids if i in CONF.pages]
fetch = search
if mode == "full":
    G = Store(S / "combo/lab-full.db")
    async def loc(q): return locate(G, q)
    fetch = graph_first(loc, by_ids, search)
DOMAIN = "kb.vkatos.internal"; ca, key = generate_trust_bundle(DOMAIN)
audit = HashChainLogger(S / f"combo/e2e-audit-{mode}.jsonl")
layer = AgentKBLayer(KBGateway([ca], audit), audit, S / "tokens", fetch=fetch)
agent = issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/requirement-agent"), ca, key)[0]
norm = lambda t: re.sub(r"\s+", " ", t.lower())
out = []
for h in json.loads((S / os.environ.get("HELDOUT", "heldout.json")).read_text())["items"]:
    t = time.time(); before = dict(TOK)
    ctx = asyncio.run(layer.read(agent, "lab@example.com", h["question"]))
    answer = generation.generate_answer(h["question"], [(s.label, s.title, s.text) for s in ctx.sources]) if ctx.status == "ok" else ""
    g = layer.guard(agent, answer, ctx)
    final = g.status  # answered | partial | refused
    has_fact = all(norm(f) in norm(g.answer) for f in h["facts"]) if h["facts"] else False
    cited = " ".join(ctx.as_sources().get(c, "") for cl in g.claims if cl.supported for c in cl.citations)
    fact_cited = all(norm(f) in norm(cited) for f in h["facts"]) if h["facts"] else False
    if h["kind"] == "answer":
        ok = final != "refused" and (has_fact or fact_cited)
    else:
        ok = final == "refused"
    row = {"id": h["id"], "kind": h["kind"], "retrieval": ctx.status, "final": final, "ok": ok, "fact_in_answer": has_fact,
           "fact_in_cited_source": fact_cited, "removed": sum(not c.supported for c in g.claims), "claims": len(g.claims),
           "prompt_tokens": TOK["prompt"] - before["prompt"], "output_tokens": TOK["out"] - before["out"],
           "llm_calls": TOK["calls"] - before["calls"], "secs": round(time.time() - t, 1), "answer": g.answer[:400]}
    out.append(row)
    print(f"{h['id']} {'PASS' if ok else 'FAIL'} {row['secs']:5.1f}s retr={ctx.status:7} final={final:8} fact={has_fact}/{fact_cited} "
          f"removed={row['removed']}/{row['claims']} tok={row['prompt_tokens']}+{row['output_tokens']} calls={row['llm_calls']}", flush=True)
audit.verify()
a = [o for o in out if o["kind"] == "answer"]; tr = [o for o in out if o["kind"] != "answer"]
print(f"[e2e/{mode}] answers {sum(o['ok'] for o in a)}/{len(a)}  traps refused {sum(o['ok'] for o in tr)}/{len(tr)}  "
      f"tokens/question {sum(o['prompt_tokens'] + o['output_tokens'] for o in out) / len(out):.0f}  "
      f"llm calls/question {sum(o['llm_calls'] for o in out) / len(out):.1f}")
json.dump(out, open(S / f"combo/e2e-result-{mode}.json", "w"), indent=1)
