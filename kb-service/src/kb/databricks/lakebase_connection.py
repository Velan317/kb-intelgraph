"""Shared Lakebase (Postgres-compatible) connection pool with OAuth token
rotation — every other lakebase_*.py module in this package uses this.

# ponytail: UNTESTED against a real workspace — no Databricks CLI, SDK, or
# ~/.databrickscfg on this machine (checked before writing this). Written
# against Databricks' documented external-app connection pattern
# (generate_database_credential + a psycopg Connection subclass that
# refreshes the token on each new pooled connection, since tokens expire
# after 60 minutes). Verify against a real workspace before trusting this
# in production — this is structurally-correct-on-paper, not proven.

Requires `databricks-sdk` and `psycopg[binary,pool]` — see
requirements-databricks.txt, not bundled into the default install.
"""
from __future__ import annotations

import os

try:
    import psycopg
    from psycopg_pool import ConnectionPool
    from databricks.sdk import WorkspaceClient
except ImportError as exc:  # pragma: no cover - exercised only with the optional deps installed
    raise ImportError(
        "lakebase_connection requires databricks-sdk and psycopg[binary,pool] — "
        "pip install -r requirements-databricks.txt"
    ) from exc


def _endpoint_name() -> str:
    name = os.environ.get("LAKEBASE_ENDPOINT_NAME")
    if not name:
        raise RuntimeError("LAKEBASE_ENDPOINT_NAME environment variable is not set")
    return name


class _OAuthConnection(psycopg.Connection):
    """Fetches a fresh 60-minute OAuth token from the workspace on every new
    pooled connection, rather than a static password that would expire."""

    @classmethod
    def connect(cls, conninfo: str = "", **kwargs):
        client = WorkspaceClient()
        credential = client.postgres.generate_database_credential(endpoint=_endpoint_name())
        kwargs["password"] = credential.token
        return super().connect(conninfo, **kwargs)


def build_connection_pool(min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """One pool per process, per Databricks' own recommended pattern —
    callers should build this once and share it, not one pool per call."""
    conninfo = (
        f"host={os.environ['LAKEBASE_HOST']} "
        f"port={os.environ.get('LAKEBASE_PORT', '5432')} "
        f"dbname={os.environ['LAKEBASE_DATABASE']} "
        f"user={os.environ['LAKEBASE_USER']} "
        "sslmode=require"
    )
    return ConnectionPool(conninfo=conninfo, connection_class=_OAuthConnection, min_size=min_size, max_size=max_size, open=True)
