"""Files the KB service needs that cannot live in the app's source or survive its local disk.

Databricks Apps: source files are capped at 10 MB and the local disk is lost on every restart. So
the models, the pre-embedded vectors and the knowledge graph are published to a Unity Catalog
volume (by the build/pre-embed job, or once by hand for the models) and copied to local disk here:

    <volume>/models/...      embedding + re-ranking model files (fastembed cache layout)
    <volume>/vectors.db      passage vectors, written by the pre-embed job
    <volume>/graph.db        intelgraph's graph, written by the graph build job
    <volume>/audit/<app>-<date>.jsonl   the service's audit chain, uploaded here (local copy is lost on restart);
                                        KB_AUDIT_VOLUME set = uploaded to that volume instead, this one stays read-only

Where these live is a still-open data-residency decision: a volume inside the client's Databricks is the
recommended option, not a settled one. Unset KB_ASSET_VOLUME = local files only (development).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


def _client():
    from databricks.sdk import WorkspaceClient  # preinstalled on Databricks Apps; app service principal auth
    return WorkspaceClient()


def _download(w, remote: str, local: Path) -> None:
    local.parent.mkdir(parents=True, exist_ok=True)
    tmp = local.with_suffix(local.suffix + ".part")
    src = w.files.download(remote).contents
    try:
        with open(tmp, "wb") as dst:
            while chunk := src.read(1 << 20):
                dst.write(chunk)
    finally:
        src.close()
    tmp.replace(local)  # readers never see a half-written file


def modified(remote: str) -> str | None:
    """Last-modified stamp of one volume file, None if it does not exist."""
    try:
        return str(_client().files.get_metadata(remote).last_modified)
    except Exception as exc:  # not found / no permission: the caller falls back, and says so in /api/health
        log.info("volume file %s unavailable: %s", remote, exc)
        return None


def pull(volume: str, name: str, local: Path) -> bool:
    """Copy <volume>/<name> to local. False (logged) when it is not there yet."""
    w = _client()
    remote = f"{volume.rstrip('/')}/{name}"
    try:
        _download(w, remote, local)
        return True
    except Exception as exc:
        log.warning("could not pull %s: %s", remote, exc)
        return False


def pull_dir(volume: str, name: str, local: Path) -> int:
    """Copy a volume directory tree (the model cache). Returns files copied."""
    w = _client()
    root = f"{volume.rstrip('/')}/{name}"
    n = 0
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(w.files.list_directory_contents(d))
        except Exception as exc:
            log.warning("could not list %s: %s", d, exc)
            return n
        for e in entries:
            if e.is_directory:
                stack.append(e.path)
            else:
                target = local / Path(e.path).relative_to(root)
                if not target.exists() or target.stat().st_size != (e.file_size or -1):
                    _download(w, e.path, target)
                    n += 1
    return n


def push(local: Path, volume: str, name: str) -> None:
    """Upload a local file to <volume>/<name>, replacing it."""
    with open(local, "rb") as f:
        _client().files.upload(f"{volume.rstrip('/')}/{name}", f, overwrite=True)


def load_secrets(scope: str, *names: str, optional: bool = False) -> None:
    """Job tasks: put each named secret of the scope into the environment, unless it is already set.
    Serverless job tasks get no secret environment variables from the job definition, so the script
    reads them itself as the job's run-as identity (needs READ on the scope). Values are never printed.
    optional: a secret that does not exist is left unset (any other failure still raises)."""
    from databricks.sdk.errors import NotFound
    for name in names:
        if not os.environ.get(name):
            try:
                os.environ[name] = _client().dbutils.secrets.get(scope, name)  # in a job: the runtime's dbutils
            except Exception as exc:
                # A missing secret is NotFound through the SDK, but the job runtime's dbutils raises
                # IllegalArgumentException("Secret does not exist ...") (seen on a real workspace, 2026-12-08).
                missing = isinstance(exc, NotFound) or "Secret does not exist" in str(exc)
                if not (optional and missing):
                    raise
