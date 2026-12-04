"""Candidate recall: is the target page among the pages each finder hands the reader (top 10)?"""
import asyncio, json, sys, time
from pathlib import Path
S = Path(__file__).resolve().parents[1]; LAB = S / "lab/hw-kb-rag-lab"
sys.path[:0] = [str(S / "pylib"), str(Path.home() / "Projects/kb-intelgraph/kb-service/src"), str(LAB / "lab"), str(Path.home() / "Projects/kb-intelgraph/intelgraph/src")]
from confluence_sim import LocalConfluence
from kb.confluence_search import collect_pages
from intelgraph.store import Store
from intelgraph.locate import locate
CONF = LocalConfluence(LAB / "knowledge_base")
G = {k: Store(S / f"combo/lab-{k}.db") for k in ("full", "titles")}
async def kb(q, n=10):
    async def search(cql, limit): return CONF.search(cql, limit)
    async def body(h): return {"id": h["content"]["id"]}
    return [p["id"] for p in (await collect_pages(q, n, search, body))["pages"]]
def items(which):
    if which == "lab":
        return [(s["id"], s["question"], s["page"]) for s in json.loads((LAB / "lab/scenarios.json").read_text())["scenarios"]
                if s.get("page") and s.get("question") and s["agent"] != "unregistered-service"]
    return [(h["id"], h["question"], h["page"]) for h in json.loads((S / "heldout.json").read_text())["items"] if h["kind"] == "answer"]
which = sys.argv[1]; K = int(sys.argv[2]) if len(sys.argv) > 2 else 10
res = {k: [] for k in ("kb", "ig_full", "ig_titles", "union")}; miss = {k: [] for k in res}
for sid, q, page in items(which):
    a = asyncio.run(kb(q, K)); b = [p["page_id"] for p in locate(G["full"], q, pages=K)["pages"]]
    c = [p["page_id"] for p in locate(G["titles"], q, pages=K)["pages"]]
    u = list(dict.fromkeys(b[:5] + a))[:K]  # graph's top 5 first, KB search fills the rest
    for k, got in (("kb", a), ("ig_full", b), ("ig_titles", c), ("union", u)):
        res[k].append(page in got)
        if page not in got: miss[k].append(sid)
    rank = lambda xs: xs.index(page) + 1 if page in xs else "-"
    print(f"{sid:4} kb={rank(a)!s:2} full={rank(b)!s:2} titles={rank(c)!s:2} union={rank(u)!s:2}  {q[:70]}")
n = len(res["kb"])
for k, v in res.items(): print(f"{k:10} recall@{K} {sum(v)}/{n}  missed {miss[k]}")