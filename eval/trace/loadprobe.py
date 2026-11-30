"""Time code.load on the saved Kafka extraction (no Graphify re-run)."""
import json, sys, time
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path.home() / "Projects/intelgraph/src"))
from intelgraph import code
from intelgraph.store import Store
[f.unlink() for f in HERE.glob("probe*.db*")]
s = Store(HERE / "probe.db")
g = json.loads((HERE / "graphify/kafka/graph.json").read_text())
t = time.time()
print("loaded code nodes", code.load(s, g, HERE / "kafka", "kafka", None), "in", round(time.time() - t), "s", flush=True)
