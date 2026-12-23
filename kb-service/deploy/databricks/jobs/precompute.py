"""Job task 2: embed the passages of pages that changed, and publish the vectors to the volume.

    python precompute.py --volume /Volumes/<cat>/<schema>/<vol> [--secret-scope <scope>]

Which pages: every Confluence page in the published graph whose last change is after this job's last
run (state file on the volume); first run = all. Pages are fetched through the SAME connector the KB
service uses, so the passage text - and therefore the vector key - is identical; a page fetched any
other way would be embedded but never found. Read identity: KB_PREEMBED_TOKEN, an Atlassian OAuth
token JSON for a read-only service account (decision D-21 is open: it reads more than any one user),
read from --secret-scope unless already in the environment.
No KB_PREEMBED_TOKEN (not in the environment, not in the scope) = this task ends successfully with "skipped: no KB_PREEMBED_TOKEN",
so a graph that was published is not reported as a failed refresh. Any other error still fails the task.
Before vectors.db is overwritten the previous one is kept in history/ (newest --keep, default 10).
Vectors only leave this job; page text is not stored. The vectors themselves are derived from page bodies, so this job refuses
to run on Databricks (only the map may be stored there); it is not in the bundle.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# Databricks runs this file with exec() and sets no __file__; its runner leaves the path in `filename`.
_here = globals().get("__file__") or globals().get("filename") or sys.argv[0]
sys.path.insert(0, str(Path(_here).resolve().parents[1]))  # bundle root: kb/ and intelgraph/ sit beside jobs/
from kb import assets, ops_checks  # noqa: E402

BATCH = 20
MAX_RETRY = 1000  # pages the account could not open last run, tried again next run; the rest wait for their next change


def graph_pages(graph: Path) -> dict[str, str]:
    """Every Confluence page in the graph: id -> its last-change stamp ("" when unknown)."""
    from intelgraph.store import Store
    s = Store(graph)
    out = {}
    for n in s.nodes(prefix="conf:"):
        a = n["attrs"]
        if not (a.get("stub") or not a.get("page_id")):
            out[str(a["page_id"])] = a.get("last_changed_at") or a.get("modified") or ""
    s.close()
    return out


def changed_pages(graph: Path, since: str | None) -> list[str]:
    return [i for i, stamp in graph_pages(graph).items() if not since or not stamp or stamp >= since]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--volume", required=True)
    ap.add_argument("--secret-scope", default="")
    ap.add_argument("--keep", type=int, default=ops_checks.keep_default())
    a = ap.parse_args()
    if os.environ.get("DATABRICKS_RUNTIME_VERSION") or os.environ.get("DATABRICKS_APP_NAME"):
        print("refused: page-body vectors may not be stored on Databricks (map only)", file=sys.stderr)
        return 1
    if a.secret_scope:
        assets.load_secrets(a.secret_scope, "KB_PREEMBED_TOKEN", optional=True)
    if not os.environ.get("KB_PREEMBED_TOKEN"):
        print("skipped: no KB_PREEMBED_TOKEN (the graph is published; vectors are not refreshed)")
        return 0
    work = Path(tempfile.mkdtemp(prefix="kb-preembed-"))
    os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
    os.environ.setdefault("KB_NONINTERACTIVE", "1")
    os.environ["KB_VECTOR_DB"] = str(work / "vectors.db")
    os.environ.setdefault("KB_MODEL_CACHE", str(work / "models"))
    assets.pull_dir(a.volume, "models", work / "models")
    assets.pull(a.volume, "vectors.db", work / "vectors.db")  # keep earlier vectors; add the new ones
    if not assets.pull(a.volume, "graph.db", work / "graph.db"):
        print("no published graph: run the graph build first", file=sys.stderr)
        return 1
    state = work / "precompute_state.json"
    last = json.loads(state.read_text()) if assets.pull(a.volume, "precompute_state.json", state) else {}
    since = last.get("since")
    from datetime import datetime, timezone
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")  # same format as intelgraph's stamps
    live = graph_pages(work / "graph.db")
    ids = list(dict.fromkeys([*changed_pages(work / "graph.db", since), *(i for i in last.get("retry", []) if i in live)]))
    token = work / "token.json"
    token.write_text(json.dumps({"tokens": json.loads(os.environ["KB_PREEMBED_TOKEN"])}))
    token.chmod(0o600)

    from kb.confluence_connector import fetch_by_ids
    from kb.precompute import warm
    n, got = 0, set()
    for i in range(0, len(ids), BATCH):
        pages = asyncio.run(fetch_by_ids(ids[i:i + BATCH], token))  # pages the account can't open are absent
        got |= {str(p["id"]) for p in pages}
        n += warm(pages)
    from kb import local_models
    db = local_models._vector_db()
    if db is not None:
        if live:  # an empty graph read is a failed build, not a reason to forget everything
            gone = local_models.purge_pages(set(live))
            print(f"forgot {gone} pages that are no longer in the graph")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.commit()
    try:
        ops_checks.snapshot(Path(a.volume), "vectors.db", a.keep)  # the volume as a path: /Volumes/... on job compute
    except OSError as exc:
        print(f"could not keep the previous vectors.db ({type(exc).__name__}): left unchanged", file=sys.stderr)
        return 1
    assets.push(work / "vectors.db", a.volume, "vectors.db")
    state.write_text(json.dumps({"since": started, "pages": len(ids), "passages": n, "retry": [i for i in ids if i not in got][:MAX_RETRY]}))
    assets.push(state, a.volume, "precompute_state.json")
    print(f"pre-embedded {len(ids)} pages, {n} passages (since {since or 'the beginning'})")
    return 0


if __name__ == "__main__":
    if rc := main():  # Databricks marks any SystemExit as a failed task, even exit 0
        sys.exit(rc)
