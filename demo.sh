#!/bin/sh
# Local demo: the KB service with its console (/), graph map (/map) and Settings (/settings) on your own machine.
#   ./demo.sh            then open http://127.0.0.1:8780/settings
# First run installs into .venv/ and builds the sample graph (orbit-notify + its page export); later runs just start.
# Two environments because the two halves pin different versions of the same package (mcp).
# GRAPH=<graph file>: serve a read-only COPY of that graph (sqlite backup API, safe with a live WAL) instead of the sample.
#   Replaces any graph already in the data dir; the source is never modified. Pair with a fresh KB_DATA_DIR.
# KB_DEMO_PAGES (set here only for the sample graph): the console reads the sample pages from eval/orbit/pages.json
#   instead of Confluence, so it answers with no sign-in. Env-only and off by default; the console shows a banner while on.
# Optional: KB_LLM=databricks:<endpoint> (or a local Ollama) so the console writes answers; PORT; KB_DATA_DIR.
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3.12}
DATA=${KB_DATA_DIR:-$HOME/.kb-intelgraph-demo}
mkdir -p "$DATA" && chmod 700 "$DATA"
[ -x .venv/kb/bin/python ] || { "$PY" -m venv .venv/kb && .venv/kb/bin/pip install -q -r kb-service/requirements-dev.txt; }
if [ -n "$GRAPH" ]; then
  python3 - "$GRAPH" "$DATA/graph.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
  chmod 600 "$DATA/graph.db"
elif [ ! -f "$DATA/graph.db" ]; then
  [ -x .venv/graph/bin/intelgraph ] || { "$PY" -m venv .venv/graph && .venv/graph/bin/pip install -q -e "./intelgraph[all]"; }
  JIRA=""; [ -f eval/orbit/jira.json ] && JIRA="--jira-json eval/orbit/jira.json"
  .venv/graph/bin/intelgraph --db "$DATA/graph.db" build --repo orbit-notify=./orbit-notify \
    --confluence-json eval/orbit/pages.json $JIRA --project-keys ORB
fi
DEMO_PAGES=""; [ -z "$GRAPH" ] && DEMO_PAGES="$PWD/eval/orbit/pages.json"
# Reuse the re-ranker and embedding models already downloaded for the eval runs (otherwise they are fetched into $DATA/models).
[ -z "$KB_MODEL_CACHE" ] && [ -d "$HOME/.cache/kb-models" ] && export KB_MODEL_CACHE="$HOME/.cache/kb-models"
# A fresh signing key each start: this is a one-person demo, no agent is calling the signed API.
KEY=$(.venv/kb/bin/python -c "import secrets; print(secrets.token_hex(32))")
echo "KB demo on http://127.0.0.1:${PORT:-8780}/settings  (signed in as demo@local, an admin). Ctrl+C stops it."
# ClamAV installed but its daemon not answering: the scan fails closed and withholds every page. For this demo only,
# hide ClamAV so the built-in signature check runs instead. Start clamd to demo with the real scanner.
if command -v clamdscan >/dev/null && ! clamdscan --ping 1 >/dev/null 2>&1; then
  echo "Note: ClamAV is installed but its daemon is not running; using the built-in scan check for this demo."
  # The Databricks SDK finds its command-line sign-in on PATH: keep that reachable for KB_LLM=databricks:...
  [ -z "$DATABRICKS_CLI_PATH" ] && command -v databricks >/dev/null && export DATABRICKS_CLI_PATH="$(command -v databricks)"
  PATH=/usr/bin:/bin
fi
cd kb-service
exec env KB_DEMO_PAGES="$DEMO_PAGES" KB_SIGNING_KEY="$KEY" KB_AGENT_PRINCIPALS='{"demo-sp":"requirement-agent"}' KB_DATA_DIR="$DATA" \
  KB_DEV_IDENTITY=demo@local KB_ADMINS=demo@local KB_EMBEDDING_BACKEND="${KB_EMBEDDING_BACKEND:-hash}" \
  KB_POLICY_PATH="$PWD/data/zerotrust_policy.json" PYTHONPATH="$PWD/src:$PWD/../intelgraph/src" \
  ../.venv/kb/bin/python -m uvicorn kb.service:create_app --factory --host 127.0.0.1 --port "${PORT:-8780}"
