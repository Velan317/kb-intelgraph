"""Job task 1: build intelgraph's graph and publish it to the volume the KB service reads.

    python build_graph.py --config <intelgraph.toml> --volume /Volumes/<cat>/<schema>/<vol> [--secret-scope <scope>]

The config names the repos (Databricks Git folder paths or remote GitHub repos), the Jira JQL and the
Confluence spaces, exactly as for intelgraph's central server. Atlassian access: ATLASSIAN_EMAIL +
ATLASSIAN_API_TOKEN (read-only service identity), read from --secret-scope unless already in the
environment. --guard builds into a copy and refuses
to publish if any source shrank badly, so a broken sync never replaces a good graph.
Keep page bodies out of the graph where CR-08 requires it: `index_body = false` in the config.
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # bundle root: kb/ and intelgraph/ sit beside jobs/
from kb import assets  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--volume", required=True)
    ap.add_argument("--secret-scope", default="")
    a = ap.parse_args()
    if a.secret_scope:  # the intelgraph subprocess below inherits them
        assets.load_secrets(a.secret_scope, "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN")
    work = Path(tempfile.mkdtemp(prefix="intelgraph-"))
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
    assets.push(db, a.volume, "graph.db")
    print("published", db.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
