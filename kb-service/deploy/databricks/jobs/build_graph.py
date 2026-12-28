"""Job task 1: build intelgraph's graph and publish it to the volume the KB service reads.

    python build_graph.py --config <intelgraph.toml> --volume /Volumes/<cat>/<schema>/<vol> [--secret-scope <scope>]
    python build_graph.py --sources-scope <scope> --volume /Volumes/<cat>/<schema>/<vol>

The config names the repos (Databricks Git folder paths or remote GitHub repos), the Jira JQL and the
Confluence spaces, exactly as for intelgraph's central server. Atlassian access: ATLASSIAN_EMAIL +
ATLASSIAN_API_TOKEN (read-only service identity), read from --secret-scope unless already in the
environment. --guard builds into a copy and refuses
to publish if any source shrank badly, so a broken sync never replaces a good graph.
--sources-scope reads what an admin saved on the KB service's Settings page (config + tokens, from that
secret scope) and writes the config itself, so no --config is needed.
graph.state.db (reviewers' verdicts, drafts, the snapshot the change history is computed against) is pulled from the volume
next to the graph before the build and published after it, so neither is lost between builds.
Before graph.db / graph.state.db are overwritten the previous published ones are copied to <volume>/history/graph-<UTC stamp>.db and
graph.state-<same stamp>.db and only the newest --keep (default 10, env KB_HISTORY_KEEP) are kept; if a copy fails the task
fails and nothing is overwritten.
Roll back with: python -m kb.ops_checks --volume <volume> --restore <graph file name> (restores the state file of that build too).
The graph is map only: titles, space names, a page's own section headings (capped), links, names, paths, dates, authors; never a page body, ticket description, commit,
PR, review or chat body, or code comment. intelgraph's Store refuses content on Databricks whatever the config says, and this
script drops the local opt-in from its environment too. A published graph from before this rule is stripped by the build.
The build also writes the graph's meaning vectors (titles, names and page headings only) with the model in <volume>/models, the same files the app loads, so build and question time run the same model and nothing is
downloaded. Without that model no vectors are written and the app's /api/health shows graph_meaning false, with the reason.
"""
import argparse
import atexit
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Databricks runs this file with exec() and sets no __file__; its runner leaves the path in `filename`.
_here = globals().get("__file__") or globals().get("filename") or sys.argv[0]
sys.path.insert(0, str(Path(_here).resolve().parents[1]))  # bundle root: kb/ and intelgraph/ sit beside jobs/
from kb import assets, ops_checks  # noqa: E402

os.environ.setdefault("INTELGRAPH_EMBED", "local")  # meaning vectors in the graph: without them lookups are word-only
os.environ.pop("INTELGRAPH_STORE_CONTENT", None)  # map only on Databricks: the build subprocess inherits this environment


def config_from_scope(scope: str, work: Path, workspace=None) -> Path:
    """Write the TOML for the Settings page's saved sources; put their tokens in the environment (never in a file)."""
    from kb.settings_store import SettingsStore, to_toml
    store = SettingsStore(Path(work), scope, workspace)
    doc = store.config()
    if not doc:
        raise SystemExit("nothing is saved in the sources scope yet: connect a source on the Settings page first")
    if tok := store.token("atlassian"):
        os.environ.setdefault("ATLASSIAN_EMAIL", doc.get("atlassian", {}).get("email", ""))
        os.environ.setdefault("ATLASSIAN_API_TOKEN", tok)
    if tok := store.token("github"):
        os.environ.setdefault("GITHUB_TOKEN", tok)
    path = Path(work) / "intelgraph.toml"
    path.write_text(to_toml(doc, Path(work) / "graph.db", Path(work) / "work"))
    path.chmod(0o600)
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="")
    ap.add_argument("--sources-scope", default="")
    ap.add_argument("--volume", required=True)
    ap.add_argument("--secret-scope", default="")
    ap.add_argument("--keep", type=int, default=ops_checks.keep_default())
    a = ap.parse_args()
    if bool(a.config) == bool(a.sources_scope):
        ap.error("give exactly one of --config or --sources-scope")
    work = Path(tempfile.mkdtemp(prefix="intelgraph-"))
    atexit.register(shutil.rmtree, work, True)  # Graphify's output (names, code comments) must not outlive the run on the compute's disk
    if a.sources_scope:
        a.config = str(config_from_scope(a.sources_scope, work))
    elif a.secret_scope:  # the intelgraph subprocess below inherits them
        assets.load_secrets(a.secret_scope, "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN")
    db = work / "graph.db"
    if assets.pull_dir(a.volume, "models", work / "models"):  # the app's own model files: no download from inside the workspace
        os.environ["KB_MODEL_CACHE"] = str(work / "models")
    state = db.with_name(Path(ops_checks.STATE).name)  # intelgraph's state_path(db): it finds the pulled file next to the graph
    if not assets.pull(a.volume, "graph.db", db):  # start from the published graph: incremental sync
        print("no published graph yet: full build")
    # A published graph from before map only (it stores content) is never copied into history/ (Rule 1); this build strips it.
    keep_old = not (db.exists() and ops_checks.stores_content(db))
    if not assets.pull(a.volume, ops_checks.STATE, state):  # verdicts and the history baseline
        print("no published state file yet: no verdicts, and this build is the history baseline")
    cmd = [shutil.which("intelgraph") or "intelgraph", "--db", str(db), "--config", a.config, "build", "--guard", "--incremental"]
    if subprocess.run(cmd).returncode != 0:
        print("build failed or guard tripped: the published graph is unchanged", file=sys.stderr)
        return 1
    # One self-contained file each: fold the WALs in before upload (the state file has its own).
    files = [p for p in (db, state) if p.exists()]
    try:
        ops_checks.fold_wal(*files)
        now = datetime.now(timezone.utc)  # one stamp: the pair of copies of the previous build
        for p in files if keep_old else []:
            ops_checks.snapshot(Path(a.volume), p.name, a.keep, now)  # the volume as a path: /Volumes/... on job compute
        if not keep_old:
            print("the previous graph stores content: not kept in history (only the map may be stored)")
    except (OSError, sqlite3.Error) as exc:
        print(f"could not keep the previous graph ({type(exc).__name__}): the published graph is unchanged", file=sys.stderr)
        return 1
    for p in files:
        assets.push(p, a.volume, p.name)
    print("published", db.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    if rc := main():  # Databricks marks any SystemExit as a failed task, even exit 0
        sys.exit(rc)
