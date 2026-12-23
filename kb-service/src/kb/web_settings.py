"""/settings: a browser page where an admin connects Confluence, Jira and GitHub, tests each, and starts a graph build.

Trust model: reading the page's state needs only the Databricks login the Apps proxy forwards (web_map.identity); a
non-admin gets only whether each source is connected, nothing that names what it reads (spaces, JQL, repositories, site,
graph totals, build or test messages).
Every change, test and build also needs the identity to be listed in KB_ADMINS (comma-separated, case-insensitive;
empty or unset means nobody, so it fails closed) and the X-KB-Console: 1 header the console uses, which a
cross-site form post cannot send. All input is validated again server-side (settings_store); the probes and
the build use only STORED settings, never an address from the request. No route returns a token, in whole or
in part: the state only says whether one is set. Each write, test, build and every refused attempt goes to the
audit chain with the caller's hash, the source name and the decision, never a value.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from datetime import date
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from kb import ops_checks, settings_probe
from kb.agent_controls import Disabled
from kb.settings_build import Builder, counts, run_subprocess
from kb.settings_store import SOURCES, SettingsStore, clean_source, clean_token
from kb.web_map import identity, person

PAGE = Path(__file__).with_name("settings.html")
NO_STORE = {"Cache-Control": "no-store"}
AUTH_REJECTED = settings_probe._status(401, "atlassian")  # what a rejected token looks like in a test result
BLANK = {"atlassian": {"url": ""}, "confluence": {"spaces": []}, "jira": {"jql": "", "project_keys": []}, "github": {"repos": []}}


def _expiry(value) -> str | None:
    """The optional token expiry the admin typed: a YYYY-MM-DD date, or blank for none."""
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ValueError("token expiry must be a date like 2027-01-31, or blank")


def _iso(t: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None


def register_settings(app: FastAPI, cfg, audit, *, store: SettingsStore | None = None,
                      client_factory=settings_probe.default_client, runner=run_subprocess, workspace=None, agents=None) -> None:
    store = store or SettingsStore.from_env(cfg.data / "settings", workspace)
    agents = agents or Disabled(store)
    agent_names = sorted(set(getattr(cfg, "principals", {}).values()))
    builder = Builder(cfg.data, store, audit, runner, workspace)
    last_test: dict[str, dict] = {}  # source -> last result; ponytail: in this process only, lost on restart
    graph_counts: list = [None, {}]  # [mtime, counts]

    def is_admin(who: str) -> bool:
        return bool(who) and person(who) in {person(a) for a in os.environ.get("KB_ADMINS", "").split(",") if a.strip()}

    def gate(request: Request, event: str, source: str = "") -> str:
        """The caller's hash when this is an admin's valid request; otherwise an audited refusal."""
        try:
            who = identity(request)
        except HTTPException:
            who = ""
        caller = hashlib.sha256(who.encode()).hexdigest()[:16]
        reason = ("no console header" if request.headers.get("x-kb-console") != "1" else
                  "no identity" if not who else "not an admin" if not is_admin(who) else "")
        if reason:
            audit.append({"event": event, "decision": "deny", "caller": caller, "source": source, "reason": reason})
            raise HTTPException(401 if reason == "no identity" else 403, "only admins can change sources")
        return caller

    def known(name: str) -> str:
        if name not in SOURCES:
            raise HTTPException(404, "unknown source")
        return name

    def log(event: str, caller: str, source: str, decision: str = "allow", **extra) -> None:
        audit.append({"event": event, "decision": decision, "caller": caller, "source": source, **extra})

    @app.get("/settings")
    def page():
        return FileResponse(PAGE, headers=NO_STORE)

    @app.get("/settings/api/state")
    def state(request: Request):
        who = identity(request)
        admin = is_admin(who)
        doc = store.config()
        at, at_token, gh_token = doc.get("atlassian"), bool(store.token("atlassian")), bool(store.token("github"))
        linked = bool(at) and at_token
        sources = {
            "atlassian": {"url": at["url"] if at else "", "token_set": at_token, "connected": linked,
                          **({"email": at["email"] if at else ""} if admin else {})},
            "confluence": {"spaces": doc.get("confluence", {}).get("spaces", []), "connected": "confluence" in doc and linked,
                           "titles_open": doc.get("confluence", {}).get("titles_open", False),
                           "titles_only": doc.get("confluence", {}).get("titles_only", False)},
            "jira": {"jql": doc.get("jira", {}).get("jql", ""), "project_keys": doc.get("jira", {}).get("project_keys", []),
                     "titles_open": doc.get("jira", {}).get("titles_open", False),
                     "connected": "jira" in doc and linked},
            "github": {"repos": doc.get("github", {}).get("repos", []), "token_set": gh_token, "connected": "github" in doc},
        }
        if at_token:  # ponytail: one extra secret read per state call on Databricks; cache if polling gets heavy
            rejected = any((last_test.get(n) or {}).get("detail", "").startswith(AUTH_REJECTED) for n in ("confluence", "jira"))
            sources["atlassian"]["token"] = ops_checks.token_status(ops_checks.read_meta(store), auth_failed=rejected)
        for n in ("confluence", "jira", "github"):
            sources[n]["test"] = last_test.get(n)
        path = cfg.data / "graph.db"
        graph: dict = {"exists": path.exists(), "modified": None, "nodes": None, "edges": None}
        if graph["exists"]:
            m = path.stat().st_mtime
            if graph_counts[0] != m:
                graph_counts[:] = [m, counts(path)]
            graph.update(modified=_iso(m), **graph_counts[1])
        ok, why = builder.availability()
        b = builder.snapshot()
        build = {"state": b["state"], "started": _iso(b["started"]), "finished": _iso(b["finished"]), "message": b["message"]}
        listed = [{"name": n, "disabled": n in agents.names()} for n in agent_names]
        if not admin:  # the read-only page: the same shape (the page reads every key), only connected/set flags filled in
            sources = {n: {**{k: v for k, v in src.items() if k in ("connected", "token_set", "titles_open", "titles_only")},
                           **BLANK[n], "test": None} for n, src in sources.items()}
            graph = {"exists": graph["exists"], "modified": graph["modified"], "nodes": None, "edges": None}
            build["message"], why, listed = "", "", []
        return JSONResponse({"me": who, "admin": admin, "sources": sources, "graph": graph, "build": build,
                             "build_available": ok, "build_unavailable_reason": why, "agents": listed}, headers=NO_STORE)

    @app.put("/settings/api/sources/{name}")
    async def save(name: str, request: Request):
        known(name)
        caller = gate(request, "kb_settings_write", name)
        try:
            body = await request.json()
        except ValueError:
            log("kb_settings_write", caller, name, "invalid")
            raise HTTPException(400, "send a JSON body")
        try:
            section = clean_source(name, body)
            raw = body.get("token") if name in ("atlassian", "github") else None
            token = clean_token(raw) if raw not in (None, "") else None  # blank = keep the stored one
            expires = _expiry(body.get("token_expires")) if name == "atlassian" else None
            if name in ("confluence", "jira") and "atlassian" not in store.config():
                raise ValueError("save the Atlassian account first: Confluence and Jira both use it")
        except ValueError as exc:
            log("kb_settings_write", caller, name, "invalid")
            raise HTTPException(400, str(exc))
        await asyncio.to_thread(store.save, name, section, token)
        if name == "atlassian" and (token is not None or "token_expires" in body):
            meta = {"saved_at": _iso(time.time())} if token is not None else ops_checks.read_meta(store)  # a new token has its own expiry
            if "token_expires" in body:
                meta["expires"] = expires
            await asyncio.to_thread(ops_checks.write_meta, store, {k: v for k, v in meta.items() if v})
        for n in (("atlassian", "confluence", "jira") if name == "atlassian" else (name,)):
            last_test.pop(n, None)  # a result for the old settings would mislead
        log("kb_settings_write", caller, name, token_changed=token is not None)
        return {"ok": True}

    @app.delete("/settings/api/sources/{name}")
    async def disconnect(name: str, request: Request):
        known(name)
        caller = gate(request, "kb_settings_disconnect", name)
        await asyncio.to_thread(store.disconnect, name)
        if name == "atlassian":
            await asyncio.to_thread(ops_checks.write_meta, store, None)
        for n in (("atlassian", "confluence", "jira") if name == "atlassian" else (name,)):
            last_test.pop(n, None)
        log("kb_settings_disconnect", caller, name)
        return {"ok": True}

    @app.post("/settings/api/test/{name}")
    async def test(name: str, request: Request):
        if name not in settings_probe.PROBES:
            raise HTTPException(404, "unknown source")
        caller = gate(request, "kb_settings_test", name)

        def probe() -> dict:
            token = store.token("github" if name == "github" else "atlassian")
            with client_factory() as client:
                return settings_probe.PROBES[name](store.config(), token, client)
        result = await asyncio.to_thread(probe)
        last_test[name] = {**result, "at": _iso(time.time())}
        log("kb_settings_test", caller, name, ok=result["ok"])
        return last_test[name]

    @app.post("/settings/api/build")
    async def build(request: Request):
        caller = gate(request, "kb_settings_build")
        ok, why = builder.availability()
        if not ok:
            log("kb_settings_build", caller, "", "unavailable")
            raise HTTPException(503, why)
        doc = store.config()
        if not {"confluence", "jira", "github"} & set(doc):
            raise HTTPException(400, "connect at least one source first")
        if "github" in doc and not store.token("github"):
            # The graph build reads every file and commit through the API: far past GitHub's limit without a token.
            raise HTTPException(400, "save a GitHub token first: building needs one, even for public repositories")
        try:
            await asyncio.to_thread(builder.start)
        except RuntimeError as exc:
            if str(exc) == "running":
                raise HTTPException(409, "a build is already running")
            raise
        except Exception:  # Builder already recorded the failure; type only goes to the caller
            raise HTTPException(502, "the build could not be started")
        log("kb_settings_build", caller, "")
        return {"ok": True}


    @app.put("/settings/api/agents/{name}")
    async def agent_state(name: str, request: Request):
        caller = gate(request, "kb_agent_state", name)
        if name not in agent_names:
            raise HTTPException(404, "unknown agent")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("disabled"), bool):
            log("kb_agent_state", caller, name, "invalid")
            raise HTTPException(400, 'send {"disabled": true} or {"disabled": false}')
        try:
            await asyncio.to_thread(agents.set, name, body["disabled"])
        except Exception as exc:  # store backend failure: type only to the log, generic to the caller
            log("kb_agent_state", caller, name, "error", error=type(exc).__name__)
            raise HTTPException(502, "the setting could not be saved")
        log("kb_agent_state", caller, name, disabled=body["disabled"])
        return {"ok": True, "disabled": body["disabled"]}
