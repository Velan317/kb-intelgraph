"""Starting a graph build from the Settings page, and keeping the running graph safe while it runs.

Trust model: the build's config is rendered from the validated stored settings (settings_store.to_toml)
and its credentials reach the child process only through its environment, never its command line or a
file. The child gets a minimal environment, not the service's own (which holds KB_SIGNING_KEY). The
build writes to a private temporary file; the live graph.db is replaced only after a successful build,
in one rename, so the running app never reads a half-built file. A failed build keeps the old graph and
its recorded message has every secret value (and the Basic-auth form of the Atlassian login) blanked.

Local mode runs the intelgraph CLI as a subprocess in a background thread. Databricks mode (the app runs
as a Databricks App) triggers the refresh job named by KB_REFRESH_JOB_ID. That path is NOT YET RUN AGAINST
A REAL WORKSPACE: it is written to the installed databricks-sdk (jobs.run_now / get_run) and tested with a
fake client only. Both runners are injectable so tests never start a real build.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from kb.settings_store import SettingsStore, to_toml

TIMEOUT = 3600  # seconds a local build may run before it is stopped
KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV", "GITHUB_API_URL",
        "KB_EMBEDDING_BACKEND", "KB_MODEL_CACHE", "INTELGRAPH_EMBED")  # the last three: without them the build writes no meaning vectors and lookups stay word-only


def cli_available() -> bool:
    # Graphify is only invoked for local code folders; the Settings page only ever configures remote repos.
    return importlib.util.find_spec("intelgraph.cli") is not None


def run_subprocess(argv: list[str], env: dict) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           errors="replace", timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return 124, f"the build was stopped after {TIMEOUT // 60} minutes"
    except OSError:
        return 127, "the build process could not be started"
    return p.returncode, p.stdout


def redact(text: str, secrets: list[str]) -> str:
    for s in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(s, "[redacted]")
    return text


def counts(path: Path) -> dict:
    """Node and edge counts of a graph file, read-only; zeros are real, None means unreadable."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            errors = con.execute("SELECT value FROM meta WHERE key = 'source_errors'").fetchone()
            return {"nodes": con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                    "edges": con.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
                    "sources_failed": sorted(json.loads(errors[0] or "{}")) if errors else []}  # names: admins only (web_settings)
        finally:
            con.close()
    except (sqlite3.Error, ValueError):
        return {"nodes": None, "edges": None}


class Builder:
    def __init__(self, data: Path, store: SettingsStore, audit, runner=run_subprocess, workspace=None):
        self.data, self.store, self.audit, self.runner = data, store, audit, runner
        self.workspace, self._lock = workspace, threading.Lock()
        self.status = {"state": "idle", "started": None, "finished": None, "message": ""}
        self.run_id: int | None = None  # Databricks job run being followed

    # -- availability
    def on_databricks(self) -> bool:
        return bool(os.environ.get("DATABRICKS_APP_NAME"))

    def availability(self) -> tuple[bool, str]:
        if self.on_databricks():
            if os.environ.get("KB_REFRESH_JOB_ID", "").isdigit():
                return True, ""
            return False, "the refresh job is not deployed"
        if not cli_available():
            return False, "intelgraph is not installed in this service, so it cannot build a graph"
        return True, ""

    def snapshot(self) -> dict:
        if self.run_id is not None and self.status["state"] == "running":
            self._follow_job()
        with self._lock:
            return dict(self.status)

    # -- start
    def start(self) -> None:
        """Raises RuntimeError("running") when a build is in progress; otherwise returns at once."""
        config = self.store.config()
        with self._lock:
            if self.status["state"] == "running":
                raise RuntimeError("running")
            self.status = {"state": "running", "started": time.time(), "finished": None, "message": ""}
        try:
            if self.on_databricks():
                self._trigger_job()
            else:
                threading.Thread(target=self._local, args=(config,), daemon=True, name="kb-settings-build").start()
        except Exception as exc:  # the thread or job could not be started: say so rather than staying "running"
            self._finish("failed", f"the build could not be started ({type(exc).__name__})")
            raise

    def _finish(self, state: str, message: str) -> None:
        with self._lock:
            self.status.update(state=state, finished=time.time(), message=message[:600])
        self.audit.append({"event": "kb_settings_build_finished", "decision": state})  # no message: it is free text

    # -- local mode
    def _local(self, config: dict) -> None:
        secrets = self.store.secret_values()
        email = config.get("atlassian", {}).get("email", "")
        base = self.data / "settings"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="build-", dir=base))  # mkdtemp is 0700
        try:
            db = work / "graph.db"
            toml = work / "intelgraph.toml"
            toml.write_text(to_toml(config, db, work / "work"))
            toml.chmod(0o600)
            env = {k: os.environ[k] for k in KEEP if k in os.environ}
            import intelgraph
            env["PYTHONPATH"] = os.pathsep.join([str(Path(intelgraph.__file__).resolve().parents[1])]
                                                + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p])
            if "atlassian" in config and (tok := self.store.token("atlassian")):
                env.update(ATLASSIAN_EMAIL=email, ATLASSIAN_API_TOKEN=tok)
                secrets.append(base64.b64encode(f"{email}:{tok}".encode()).decode())
            if tok := self.store.token("github"):
                env["GITHUB_TOKEN"] = tok
            code, out = self.runner([sys.executable, "-m", "intelgraph.cli", "--db", str(db), "--config", str(toml), "build"], env)
            if code != 0 or not db.exists():
                tail = "\n".join(out.strip().splitlines()[-8:])
                self._finish("failed", redact(tail or f"the build exited with code {code}", secrets))
                return
            con = sqlite3.connect(db)
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # one self-contained file, as the build job does
            con.execute("PRAGMA journal_mode=DELETE")
            con.close()
            c = counts(db)
            live = self.data / "graph.db"
            os.replace(db, live)  # one rename: readers see the old graph or the new one, never a partial file
            for suffix in ("-wal", "-shm"):  # ponytail: leftovers of the replaced file; a reader open during the swap reopens on mtime
                Path(str(live) + suffix).unlink(missing_ok=True)
            self._finish("ok", f"built {c['nodes']} nodes and {c['edges']} edges")
        except Exception as exc:  # never leave the page stuck on "running"; the type only, as the message could hold a secret
            self._finish("failed", redact(f"the build failed unexpectedly ({type(exc).__name__})", secrets))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # -- Databricks mode
    def _jobs(self):
        if self.workspace is None:
            from databricks.sdk import WorkspaceClient
            self.workspace = WorkspaceClient
        return self.workspace().jobs

    def _trigger_job(self) -> None:
        run = self._jobs().run_now(job_id=int(os.environ["KB_REFRESH_JOB_ID"]))
        self.run_id = run.run_id
        with self._lock:
            self.status["message"] = f"refresh job run {self.run_id} started"

    def _follow_job(self) -> None:
        try:
            state = self._jobs().get_run(self.run_id).state
        except Exception as exc:  # a status lookup failing must not break the page
            with self._lock:
                self.status["message"] = f"refresh job run {self.run_id} started (status unavailable: {type(exc).__name__})"
            return
        life = getattr(state.life_cycle_state, "value", state.life_cycle_state)
        if life in ("TERMINATED", "SKIPPED", "INTERNAL_ERROR"):
            result = getattr(state.result_state, "value", state.result_state)
            self.run_id = None
            ok = life == "TERMINATED" and result == "SUCCESS"
            self._finish("ok" if ok else "failed", f"refresh job run {'finished' if ok else 'did not succeed'} ({result or life})")
