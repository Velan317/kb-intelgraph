"""Databricks Apps entry point: `uvicorn app:app` (see app.yaml). All logic is in kb.service."""
from kb.service import create_app

app = create_app()
