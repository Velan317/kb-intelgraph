"""End to end through AgentKBLayer: KB search alone vs intelgraph-first (graph_first), on the lab's
local Confluence. usage: replay.py lab|heldout kb|full|titles [ids...]"""
import asyncio, json, os, re, sys, time
from pathlib import Path
S = Path(__file__).resolve().parents[1]; LAB = S / "lab/hw-kb-rag-lab"
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
os.environ.setdefault("KB_POLICY_PATH", str(Path.home() / "Projects/kb-intelgraph/kb-service/data/zerotrust_policy.json"))
sys.path[:0] = [str(S / "pylib"), str(S / "baseline"), str(LAB / "lab")]
from confluence_sim import LocalConfluence
from kb.agent_kb_layer import AgentKBLayer
from kb.audit_log import HashChainLogger
from kb.confluence_search import collect_pages
from kb.intelgraph_fetch import graph_first
from kb.zerotrust.gateway import AccessDenied, KBGateway
from kb.zerotrust.spiffe_id import parse_spiffe_id
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid
from intelgraph.store import Store
from intelgraph.locate import locate
from kb import local_models
_vec = {}; _embed = local_models.embed_passages
def _cached(texts):  # eval-only: pages recur across questions; same vectors, embedded once
    new = [t for t in dict.fromkeys(texts) if t not in _vec]
    if new: _vec.update(zip(new, _embed(new)))
    return [_vec[t] for t in texts]
local_models.embed_passages = _cached

which, mode, only = sys.argv[1], sys.argv[2], set(sys.argv[3:])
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
    async def loc(q): return locate(G, q)
    fetch = graph_first(loc, by_ids, search)
DOMAIN = "kb.vkatos.internal"; ca, key = generate_trust_bundle(DOMAIN)
audit = HashChainLogger(S / f"combo/audit-{which}-{mode}.jsonl")
layer = AgentKBLayer(KBGateway([ca], audit), audit, S / "tokens", fetch=fetch)
cert = lambda a: issue_leaf_svid(parse_spiffe_id(f"spiffe://{DOMAIN}/agent/{a}"), ca, key)[0]
has = lambda f, t: re.search(re.escape(f) if which == "heldout" else f, t, re.I | re.S) is not None
if which == "lab":
    SC = json.loads((LAB / "lab/scenarios.json").read_text())["scenarios"]
    Q = {s["id"]: s.get("question") for s in SC}; PREVIOUS = {"N10": Q["P02"], "N16": Q["P17"]}
else:
    SC = [{**h, "check": "answer" if h["kind"] == "answer" else "refuse", "agent": "requirement-agent"}
          for h in json.loads((S / "heldout.json").read_text())["items"]]; PREVIOUS = {}
out = []; t0 = time.time()
for s in SC:
    if only and s["id"] not in only: continue
    up = s.get("upload"); files = [(Path(up["file"]).name, (LAB / up["file"]).read_bytes())] if up else []
    t = time.time(); agent = s.get("agent", "requirement-agent")
    try:
        ctx = asyncio.run(layer.read(cert(agent), "lab@example.com", s.get("question") or "Read the attached file.",
                                     previous=PREVIOUS.get(s["id"]), files=files))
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
    out.append({"id": s["id"], "ok": ok, "status": ctx.status, "facts": got, "target_in_sources": tgt in srcs, "kind": s["check"], "style": s.get("style")})
    print(f"{s['id']} {'PASS' if ok else 'FAIL'} {time.time()-t:4.1f}s {ctx.status:7} facts={got}/{len(facts)} tgt={tgt in srcs} "
          f"src={[x.title[:28] for x in ctx.sources][:3]} {ctx.refusal_reason or ''}", flush=True)
audit.verify()
n = len(out); p = sum(o["ok"] for o in out)
print(f"[{which}/{mode}] passed {p}/{n} failed={[o['id'] for o in out if not o['ok']]} time={time.time()-t0:.0f}s calls={calls}")
json.dump(out, open(S / f"combo/result-{which}-{mode}.json", "w"), indent=1)