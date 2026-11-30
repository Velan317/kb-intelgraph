"""Embeds a metrics snapshot into docs/kb_dashboard_template.html and
writes docs/kb_dashboard.html — a static snapshot, not a live view (see
the module docstring in metrics.py for why: no backend to poll from a
sandboxed page).

Source is Lakebase when LAKEBASE_HOST is configured (reads the latest row
`kb.metrics.py` emitted there), otherwise the local JSON file — untested
against a real Lakebase instance either way, but never breaks the local
path. Run after metrics.py:

    PYTHONPATH=src .venv/bin/python src/kb/metrics.py
    PYTHONPATH=src .venv/bin/python src/kb/generate_dashboard.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.parent
TEMPLATE_PATH = REPO_ROOT / "docs" / "kb_dashboard_template.html"
OUTPUT_PATH = REPO_ROOT / "docs" / "kb_dashboard.html"
SNAPSHOT_PATH = REPO_ROOT / "data" / "metrics_snapshot.json"


def _load_snapshot() -> tuple[dict, str]:
    """Returns (snapshot, source_label) — Lakebase first if configured."""
    if os.environ.get("LAKEBASE_HOST"):
        from kb.databricks.lakebase_connection import build_connection_pool
        from kb.databricks.lakebase_metrics import LakebaseMetricsStore

        pool = build_connection_pool()
        latest = LakebaseMetricsStore(pool).latest()
        if latest is not None:
            return latest, "lakebase"
        print("Lakebase configured but no snapshot rows yet — falling back to local file")

    if not SNAPSHOT_PATH.exists():
        raise SystemExit(f"{SNAPSHOT_PATH} not found — run src/kb/metrics.py first")
    return json.loads(SNAPSHOT_PATH.read_text()), "local_file"


def main() -> None:
    snapshot, source = _load_snapshot()
    snapshot["_dashboard_read_from"] = source
    template = TEMPLATE_PATH.read_text()
    output = template.replace("__METRICS_JSON__", json.dumps(snapshot))
    OUTPUT_PATH.write_text(output)
    print(f"wrote {OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size} bytes), source={source}")


if __name__ == "__main__":
    main()
