"""/map: intelgraph's read-only graph page, served by the KB service over its own graph file.

Only the read routes the page needs exist, under /map/api/. Everything that writes, or needs data the
app does not have (drafts, review, write-back, accuracy, changes, users, source), answers 404 and its
buttons are hidden by override.js/css, so intelgraph's app.js is used unchanged.

On a deployed app (DATABRICKS_APP_NAME set) every route runs under an intelgraph access list (query.ALLOW):
pages and tickets are invisible unless an admin opened their source on the Settings page, and the same
list is applied to search, paths, details, cards and link evidence. If Settings cannot be read, they stay
hidden. Code, files and commits are always visible. Locally (no DATABRICKS_APP_NAME) everything is shown.
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:"
ASSETS = {"app.js", "app.css", "panel.js", "force-graph.min.js"}
# The page calls absolute /api/... paths, which are the service's own: send them to /map/api/.
OVERRIDE_JS = r"""
const f = window.fetch;
window.fetch = (u, o) => {
  const x = new URL(u, location.href);
  return f(x.origin === location.origin && x.pathname.startsWith('/api/') ? '/map' + x.pathname + x.search : u, o);
};
const HIDE = new Set(['Source', 'Draft tickets & page', 'Propose drafts']);
new MutationObserver(() => document.querySelectorAll('#panel button').forEach((b) => {
  if (HIDE.has(b.textContent.trim())) b.hidden = true;
})).observe(document.documentElement, { childList: true, subtree: true });
"""
OVERRIDE_CSS = ("#btn-accuracy, #btn-review, #btn-changes, #btn-drafts { display: none !important; }\n"
                ".top-actions a { font: inherit; color: var(--text); background: var(--panel-2); border: 1px solid var(--border);"
                " border-radius: 6px; padding: 4px 10px; text-decoration: none; }\n.top-actions a:hover { border-color: var(--muted); }\n")
NODE_DROP = ("review", "rejected", "card", "text")  # review data, and page/ticket text beyond the title


def identity(request: Request) -> str:
    """The Databricks login forwarded by the Apps proxy. KB_DEV_IDENTITY is for local screenshots only."""
    who = (request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-user")
           or ("" if os.environ.get("DATABRICKS_APP_NAME") else os.environ.get("KB_DEV_IDENTITY", "")))  # never in a deployed app
    if not who:
        raise HTTPException(401, "sign in to Databricks first")
    return who


SETTINGS_TTL = 5.0  # seconds a read of the Settings is reused; tests set 0
log = logging.getLogger(__name__)


def access_list(store, config: dict) -> tuple[str, ...]:
    """The intelgraph access list for a deployed app: every acl in the graph except Confluence and Jira,
    plus those two only when an admin opened them. "none:" keeps the list non-empty (empty = see all)."""
    open_ = tuple(f"{n}:" for n in ("confluence", "jira") if config.get(n, {}).get("titles_open") is True)
    rest = tuple(r[0] for r in store.db.execute("SELECT DISTINCT acl FROM nodes")
                 if r[0] and not r[0].startswith(("confluence:", "jira:")))
    return ("none:",) + rest + open_


def register_map(app: FastAPI, handle, settings=None) -> None:
    from intelgraph import query
    from intelgraph.ui import STATIC, View
    from kb.settings_store import SettingsStore
    settings = settings or SettingsStore.from_env(Path(handle.path).parent / "settings")
    cached: dict = {}  # (store, allow) -> view; the handle reopens the store when the graph file changes
    opened: list = [0.0, {}]  # [read at, config]

    def config() -> dict:
        if time.monotonic() - opened[0] >= SETTINGS_TTL:
            try:
                opened[1] = settings.config()
            except Exception as exc:  # any backend failure: fail closed, nothing is open
                log.warning("map: Settings unreadable (%s); titles hidden", type(exc).__name__)
                opened[1] = {}
            opened[0] = time.monotonic()
        return opened[1]

    def allow_for(store) -> tuple[str, ...] | None:
        """None locally; on a deployed app the access list under the current Settings (hidden if unreadable)."""
        return access_list(store, config()) if os.environ.get("DATABRICKS_APP_NAME") else None
    app.state.graph_allow = allow_for  # the question console applies the same rule to the pages it names

    def view() -> View:
        """The view for this request's access list, which is also installed for every query call the route makes."""
        try:
            store = handle.get()
        except FileNotFoundError:
            raise HTTPException(404, "no graph published yet")
        allow = allow_for(store)
        query.ALLOW.set(allow)
        if (key := (store, allow)) not in cached:
            cached.clear()
            cached[key] = View(store)
        return cached[key]

    @app.get("/map")
    @app.get("/map/")
    def page(request: Request):
        identity(request)
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        html = re.sub(r'(href|src)="/(app\.css|force-graph\.min\.js|panel\.js|app\.js)"', r'\1="/map/static/\2"', html)
        html = html.replace('<link rel="icon"', '<link rel="stylesheet" href="/map/static/override.css">\n<link rel="icon"', 1)
        html = html.replace('<div class="top-actions">', '<div class="top-actions"><a href="/">Console</a><a href="/settings">Settings</a>', 1)
        html = html.replace("<script", '<script src="/map/static/override.js"></script>\n<script', 1)  # before app.js starts fetching
        return Response(html, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": CSP, "Cache-Control": "no-store"})

    @app.get("/map/static/{name}")
    def static(name: str):
        if name == "override.js":
            return Response(OVERRIDE_JS, media_type="text/javascript")
        if name == "override.css":
            return Response(OVERRIDE_CSS, media_type="text/css")
        if name not in ASSETS:
            raise HTTPException(404)
        return Response((STATIC / name).read_bytes(), media_type="text/javascript" if name.endswith(".js") else "text/css")

    # async: runs on the event-loop thread, the only thread that touches the SQLite connection.
    @app.get("/map/api/{name}")
    async def api(name: str, request: Request):
        identity(request)
        q = request.query_params
        repo = q.get("repo") or None
        token = query.ALLOW.set(None)
        try:
            if name == "graph":
                return view().graph(repo)
            if name == "repos":
                return view().repos()
            if name == "search":
                return view().search(q.get("q", ""), repo)
            if name == "path":
                return {"path": view().path(q["a"], q["b"], repo)}
            if name in ("node", "expand", "impact"):
                out = getattr(view(), name)(q["id"], repo)
                return {k: v for k, v in out.items() if k not in NODE_DROP} if name == "node" else out
        except KeyError:
            raise HTTPException(404, "unknown node or missing parameter")
        finally:
            query.ALLOW.reset(token)
        return JSONResponse({"detail": "not available on this map"}, status_code=404)
