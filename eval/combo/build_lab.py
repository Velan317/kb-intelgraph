"""Load the lab's 914 pages into two intelgraph graphs: full text, and titles only (residency mode)."""
import json, sys, time
from pathlib import Path
from intelgraph.store import Store
from intelgraph import confluence
LAB = Path(sys.argv[1]); OUT = Path(sys.argv[2])
man = json.loads((LAB / "knowledge_base/manifest.json").read_text())
sys.path.insert(0, str(LAB / "lab"))
from confluence_sim import LocalConfluence
conf = LocalConfluence(LAB / "knowledge_base")
pages = [{"id": p.id, "title": p.title, "spaceKey": p.space_key, "body": {"storage": {"value": p.body}},
          "_links": {"webui": f"/spaces/{p.space_key}/pages/{p.id}"}} for p in conf.pages.values()]
for name, body in (("lab-full.db", True), ("lab-titles.db", False)):
    for f in OUT.glob(name + "*"): f.unlink()
    t = time.time(); s = Store(OUT / name)
    confluence.load(s, pages, "https://kb.local", index_body=body); s.close()
    print(name, len(pages), f"{time.time()-t:.1f}s")