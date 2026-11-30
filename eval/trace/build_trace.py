"""Build the Kafka traceability graph with intelgraph's own pipeline, then load the sampled PRs.
Run with the intelgraph venv. usage: build_trace.py build|prs"""
import json, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path.home() / "Projects/intelgraph/src"))
from intelgraph import build, github, link
from intelgraph.store import Store

db = HERE / "kafka.db"
if sys.argv[1] == "build":
    for f in [*HERE.glob("kafka.db*"), *HERE.glob("kafka.state.db*")]:
        f.unlink()
    store = Store(db)
    t = time.time()
    a = build.Args(repo=[f"kafka={HERE / 'kafka'}"], jira_json=str(HERE / "jira.json"), confluence_json=str(HERE / "confluence.json"),
                   jira_url="https://issues.apache.org/jira", project_keys="KAFKA", authors=False, check_calls=False)
    report = build.run(store, a)
    print(json.dumps({k: v for k, v in report.items() if k not in ("notes", "cards")}, default=str)[:3000])
    print(f"build {time.time() - t:.0f}s")
else:
    store = Store(db)
    t = time.time()
    projects = build.known_projects(store, "KAFKA")
    github.load(store, json.loads((HERE / "prs.json").read_text()), "kafka", projects)
    print("relink", link.run(store, projects), f"prs+relink {time.time() - t:.0f}s")
print("nodes", store.db.execute("select count(*) from nodes").fetchone()[0], "edges", store.db.execute("select count(*) from edges").fetchone()[0])
store.close()
