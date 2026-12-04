"""Stand-in for 'pages are embedded when they change': embed every page the questions' graph +
search would fetch (ALL=1: every page, as the real pre-embed job does), into KB_VECTOR_DB. Timed separately - it is sync-time cost, not question time."""
import asyncio, json, os, sys, time
from pathlib import Path
S = Path(__file__).resolve().parents[1]; LAB = S / "lab/hw-kb-rag-lab"
os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
os.environ.setdefault("KB_POLICY_PATH", str(Path.home() / "Projects/kb-intelgraph/kb-service/data/zerotrust_policy.json"))
sys.path[:0] = [str(S / "pylib"), str(Path.home() / "Projects/kb-intelgraph/kb-service/src"), str(LAB / "lab"), str(Path.home() / "Projects/kb-intelgraph/intelgraph/src")]
from confluence_sim import LocalConfluence
from kb.confluence_search import collect_pages
from kb.precompute import warm
from intelgraph.store import Store
from intelgraph.locate import locate
CONF = LocalConfluence(LAB / "knowledge_base"); G = Store(S / "combo/lab-full.db")
async def search_ids(q, n=10):
    async def cql(c, limit): return CONF.search(c, limit)
    async def body(h): return {"id": h["content"]["id"]}
    return [p["id"] for p in (await collect_pages(q, n, cql, body))["pages"]]
qs = [s["question"] for s in json.loads((LAB / "lab/scenarios.json").read_text())["scenarios"] if s.get("question")]
qs += [h["question"] for h in json.loads((S / os.environ.get("HELDOUT", "heldout.json")).read_text())["items"]]
ids = set(CONF.pages) if os.environ.get("ALL") else set()
for q in ([] if ids else qs):
    ids |= set(asyncio.run(search_ids(q))) | {p["page_id"] for p in locate(G, q, pages=3)["pages"]}
pages = [{"id": i, "title": CONF.pages[i].title, "body": CONF.get_content(i)["data"]["body"]["value"]} for i in ids if i in CONF.pages]
t = time.time(); n = warm(pages)
print(f"warmed {len(pages)} pages, {n} passages in {time.time()-t:.0f}s ({(time.time()-t)/max(len(pages),1):.2f}s/page)")
