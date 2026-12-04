"""Pre-embed the ORBIT test pages exactly as the pre-embed job would (same connector, same passages)."""
import asyncio, json, os, sys
from pathlib import Path
O = Path.home() / "Projects/kb-intelgraph/eval/orbit"
sys.path.insert(0, str(Path.home() / "Projects/kb-intelgraph/kb-service/src"))
os.environ["KB_EMBEDDING_BACKEND"] = "local"; os.environ["KB_VECTOR_DB"] = str(O / "vectors.db"); os.environ["KB_NONINTERACTIVE"] = "1"
from kb.confluence_connector import fetch_by_ids
from kb.precompute import warm
from kb import local_models
ids = [p["id"] for p in json.loads((O / "pages.json").read_text())]
pages = asyncio.run(fetch_by_ids(ids))
n = warm(pages)
db = local_models._vector_db(); db.execute("PRAGMA wal_checkpoint(TRUNCATE)"); db.commit()
print(len(pages), "pages,", n, "passages;", [r for r in db.execute("select count(*), count(distinct page) from passage")])
