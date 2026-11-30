"""Demo entry point; the connector now lives in the package (kb.confluence_connector)
so every agent's KB access layer uses the same code. `python confluence_mcp.py login` still works."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from kb.confluence_connector import *  # noqa: E402,F401,F403
from kb.confluence_connector import fetch_pages  # noqa: E402,F401

if __name__ == "__main__":
    runpy.run_module("kb.confluence_connector", run_name="__main__")
