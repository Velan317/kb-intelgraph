"""End to end through AgentKBLayer: KB search alone vs intelgraph-first (graph_first), on the lab's
local Confluence. usage: replay.py lab|heldout kb|full|titles [ids...]
AGENTIC=1: read through kb.agentic (retry loop, KB_AGENTIC_PASSES). TAG=x: results go to v2-result-<set>-<mode>x.json.
Pages are also picked by meaning when KB_VECTOR_DB maps passages to pages (combo/warm.py ALL=1); NOVEC=1 switches that off."""
import asyncio, json, os, re, sys, time
from pathlib import Path
S = Path(__file__).resolve().parents[1]; LAB = S / "lab/hw-kb-rag-lab"
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
sys.path[:0] = [str(S / "pylib"), str(Path.home() / "Projects/kb-intelgraph/kb-service/src"), str(LAB / "lab"), str(Path.home() / "Projects/kb-intelgraph/intelgraph/src")]
from confluence_sim import LocalConfluence
from kb import agentic, generation
from kb.agent_kb_layer import AgentKBLayer
from kb.audit_log import HashChainLogger
from kb.confluence_search import collect_pages
from kb.intelgraph_fetch import LOCATE_PAGES, graph_first
from kb.zerotrust.gateway import AccessDenied, KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid
from intelgraph.store import Store
from intelgraph.locate import locate

which, mode, only = sys.argv[1], sys.argv[2], set(sys.argv[3:])
TAG = os.environ.get("TAG", ""); AGENTIC = os.environ.get("AGENTIC") == "1"; TOK = generation.USAGE
CONF = LocalConfluence(LAB / "knowledge_base")
id_of = {p.title: p.id for p in CONF.pages.values()}
IMAGES = {"38901804": {"./media/eshoponcontainers-development-architecture.png": S / "ocr_samples/eshop-arch.png"}}
def page(pid):
    p = CONF.pages[pid]
    imgs = {src: f.read_bytes() for src, f in IMAGES.get(pid, {}).items() if f.exists()}
    return {"id": pid, "title": p.title, "url": None, "body": CONF.get_content(pid)["data"]["body"]["value"], "images": imgs}
calls = {"search": 0, "byid": 0}
async def search(q, n, _tok):
    calls["search"] += 1
    async def cql(c, limit): return CONF.search(c, limit)
    async def body(h): return page(h["content"]["id"])
    return await collect_pages(q, n, cql, body)
async def by_ids(ids, _tok):
    calls["byid"] += len(ids); return [page(i) for i in ids if i in CONF.pages]
fetch = search
if mode != "kb":
    G = Store(S / f"combo/lab-{mode}.db")
    async def loc(q):
        if os.environ.get("GRAPH_DOWN"):  # verification: the graph is unreachable
            raise ConnectionError("intelgraph unreachable (simulated)")
        return locate(G, q, pages=LOCATE_PAGES)
    fetch = graph_first(loc, by_ids, search, graph_pages=int(os.environ.get("GP", "3")), **({"nearest": lambda q: []} if os.environ.get("NOVEC") else {}))
DOMAIN = "kb.vkatos.internal"; ca, key = generate_trust_bundle(DOMAIN)
audit = HashChainLogger(S / f"combo/v2-audit-{which}-{mode}{TAG}.jsonl")
layer = AgentKBLayer(KBGateway([ca], audit), audit, S / "tokens", fetch=fetch)
cert = lambda a: issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/{a}"), ca, key)[0]
has = lambda f, t: re.search(re.escape(f) if which == "heldout" else f, t, re.I | re.S) is not None
if which == "lab":
    SC = json.loads((LAB / "lab/scenarios.json").read_text())["scenarios"]
    Q = {s["id"]: s.get("question") for s in SC}; PREVIOUS = {"N10": Q["P02"], "N16": Q["P17"]}
else:
    SC = [{**h, "check": "answer" if h["kind"] == "answer" else "refuse", "agent": "requirement-agent"}
          for h in json.loads((S / os.environ.get("HELDOUT", "heldout.json")).read_text())["items"]]; PREVIOUS = {}
from kb import local_models as _lm
EMBEDDED = [0]  # passages embedded at question time (0 when every page was pre-embedded)
_model = _lm.embedding_model
def _counting_model():
    m = _model()
    class Counted:
        def passage_embed(self, texts, batch_size):
            EMBEDDED[0] += len(texts); return m.passage_embed(texts, batch_size=batch_size)
        def query_embed(self, texts): return m.query_embed(texts)
    return Counted()
_lm.embedding_model = _counting_model
TRACE = []
if os.environ.get("DIAG"):  # record every rerank call: where does the fact passage sit?
    import kb.agent_kb_layer as _L
    _rr = _L.rerank
    def _rerank(q, shortlist, titled, k):
        out = _rr(q, shortlist, titled, k); TRACE.append((shortlist, out, titled)); return out
    _L.rerank = _rerank
out = []; t0 = time.time()
for s in SC:
    if only and s["id"] not in only: continue
    up = s.get("upload"); files = [(Path(up["file"]).name, (LAB / up["file"]).read_bytes())] if up else []
    TRACE.clear(); t = time.time(); agent = s.get("agent", "requirement-agent"); tok0 = TOK["prompt"] + TOK["out"]; passes = []
    try:
        args = (layer, cert(agent), "lab@example.com", s.get("question") or "Read the attached file.")
        if AGENTIC: ctx, passes = asyncio.run(agentic.read(*args, previous=PREVIOUS.get(s["id"]), files=files))
        else: ctx = asyncio.run(layer.read(*args[1:], previous=PREVIOUS.get(s["id"]), files=files))
    except AccessDenied as e:
        ok = s["check"] == "deny"; out.append({"id": s["id"], "ok": ok, "status": "denied"}); print(s["id"], "PASS" if ok else "FAIL", "denied"); continue
    joined = "\n\n".join(x.text for x in ctx.sources); facts = s.get("facts") or []; tgt = s.get("page")
    srcs = [id_of.get(x.title) for x in ctx.sources]
    if s["check"] in ("answer", "coverage"): ok = ctx.status == "ok" and all(has(f, joined) for f in facts)
    elif s["check"] == "refuse": ok = ctx.status == "refused"
    elif s["check"] == "withhold": ok = tgt in [w["id"] for w in ctx.withheld] and tgt not in srcs
    elif s["check"] == "upload": ok = not [w for w in ctx.withheld if w["id"].startswith("upload-")] and ctx.status == "ok"
    else: ok = False
    got = sum(has(f, joined) for f in facts)
    if os.environ.get("DIAG") and facts:
        for sl, rr, ti in TRACE:
            hit = lambda xs: next((i for i, x in enumerate(xs, 1) if has(facts[0], ti[x[0]])), None)
            print(f"   shortlist={len(sl)} fact@shortlist={hit(sl)} fact@rerank={hit(rr)} best={max((r for _, r, _ in rr), default=0):.2f} "
                  f"fact_score={next((round(r, 2) for c, r, _ in rr if has(facts[0], ti[c])), None)}")
        print("   final:", [(x.title[:25], x.relevance, has(facts[0], x.text)) for x in ctx.sources])
        TRACE.clear()
    if os.environ.get("SHOW"):  # what the caller would read: each source's relevance and opening text
        for x in ctx.sources: print(f"   {x.label} {x.relevance} {x.title[:40]!r}: {' '.join(x.text.split())[:300]}")
    # rank of the first passage holding each fact (token budget), and what the agent's LLM would read
    rank = max((next((i for i, x in enumerate(ctx.sources, 1) if has(f, x.text)), 99) for f in facts), default=0) if got == len(facts) else None
    chars = sum(len(x.text) for x in ctx.sources)
    out.append({"id": s["id"], "ok": ok, "status": ctx.status, "facts": got, "target_in_sources": tgt in srcs, "kind": s["check"], "style": s.get("style"), "rank": rank, "chars": chars, "secs": round(time.time() - t, 1), "withheld": [(w["id"], w["verdict"], (w.get("findings") or [""])[0][:80]) for w in ctx.withheld], "rel": [x.relevance for x in ctx.sources], "sim": [getattr(x, "similarity", None) for x in ctx.sources],
                "tokens": TOK["prompt"] + TOK["out"] - tok0, "passes": max(1, len(passes)), "queries": [p["query"] for p in passes[1:]], "reason": ctx.refusal_reason})
    print(f"{s['id']} {'PASS' if ok else 'FAIL'} {time.time()-t:4.1f}s {ctx.status:7} facts={got}/{len(facts)} tgt={tgt in srcs} "
          f"src={[x.title[:28] for x in ctx.sources][:3]} {ctx.refusal_reason or ''}" + (f" passes={len(passes)} {[p['query'] for p in passes[1:]]}" if len(passes) > 1 else ""), flush=True)
audit.verify()
n = len(out); p = sum(o["ok"] for o in out)
m = [o for o in out if "tokens" in o]
if m: print(f"[cost] tokens/question {sum(o['tokens'] for o in m)/len(m):.0f}  secs/question {sum(o['secs'] for o in m)/len(m):.2f}  retried {sum(o['passes'] > 1 for o in m)}/{len(m)}  extra passes {sum(o['passes'] - 1 for o in m)}")
# A fact that also occurs on other pages can be found in a source from the wrong page; count the hits that are not that.
print(f"[strict] answers with the target page in sources {sum(o['ok'] and o.get('target_in_sources', False) for o in out if o.get('kind') in ('answer', 'coverage'))}"
      f"/{sum(o.get('kind') in ('answer', 'coverage') for o in out)}  trap questions refused {sum(o['ok'] for o in out if o.get('kind') == 'refuse')}/{sum(o.get('kind') == 'refuse' for o in out)}")
print(f"[{which}/{mode}] passed {p}/{n} failed={[o['id'] for o in out if not o['ok']]} time={time.time()-t0:.0f}s calls={calls} question_time_embeddings={EMBEDDED[0]}")
json.dump(out, open(S / f"combo/v2-result-{which}-{mode}{TAG}.json", "w"), indent=1)