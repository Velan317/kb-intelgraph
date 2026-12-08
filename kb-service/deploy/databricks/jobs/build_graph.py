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
Before graph.db is overwritten the previous published one is copied to <volume>/history/graph-<UTC stamp>.db and only the
newest --keep (default 10, env KB_HISTORY_KEEP) are kept; if that copy fails the task fails and nothing is overwritten.
Roll back with: python -m kb.ops_checks --volume <volume> --restore <file name>.
Keep page bodies out of the graph where data residency requires it: `index_body = false` in the config.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Databricks runs this file with exec() and sets no __file__; its runner leaves the path in `filename`.
_here = globals().get("__file__") or globals().get("filename") or sys.argv[0]
sys.path.insert(0, str(Path(_here).resolve().parents[1]))  # bundle root: kb/ and intelgraph/ sit beside jobs/
from kb import assets, ops_checks  # noqa: E402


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
    if a.sources_scope:
        a.config = str(config_from_scope(a.sources_scope, work))
    elif a.secret_scope:  # the intelgraph subprocess below inherits them
        assets.load_secrets(a.secret_scope, "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN")
    db = work / "graph.db"
    if not assets.pull(a.volume, "graph.db", db):  # start from the published graph: verdicts, history, incremental sync
        print("no published graph yet: full build")
    cmd = [shutil.which("intelgraph") or "intelgraph", "--db", str(db), "--config", a.config, "build", "--guard", "--incremental"]
    if subprocess.run(cmd).returncode != 0:
        print("build failed or guard tripped: the published graph is unchanged", file=sys.stderr)
        return 1
    # One self-contained file: fold the WAL in before upload.
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    try:
        ops_checks.snapshot(Path(a.volume), "graph.db", a.keep)  # the volume as a path: /Volumes/... on job compute
    except OSError as exc:
        print(f"could not keep the previous graph ({type(exc).__name__}): the published graph is unchanged", file=sys.stderr)
        return 1
    assets.push(db, a.volume, "graph.db")
    print("published", db.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    if rc := main():  # Databricks marks any SystemExit as a failed task, even exit 0
        sys.exit(rc)
