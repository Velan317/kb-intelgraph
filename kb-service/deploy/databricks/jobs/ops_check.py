"""Job task: operations checks on the volumes (stale graph, audit alerts, audit retention, rollback).
Arguments are those of `python -m kb.ops_checks` (see kb/ops_checks.py); a non-zero result fails the task, which alerts."""
import sys
from pathlib import Path

# Databricks runs this file with exec() and sets no __file__; its runner leaves the path in `filename`.
_here = globals().get("__file__") or globals().get("filename") or sys.argv[0]
sys.path.insert(0, str(Path(_here).resolve().parents[1]))  # bundle root: kb/ sits beside jobs/
from kb import ops_checks  # noqa: E402

if __name__ == "__main__":
    if rc := ops_checks.main(sys.argv[1:]):  # Databricks marks any SystemExit as a failed task, even exit 0
        sys.exit(rc)
