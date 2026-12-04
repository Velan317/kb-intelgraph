"""/map: intelgraph's read-only graph page, served by the KB service over its own graph file.

Only the read routes the page needs exist, under /map/api/. Everything that writes, or needs data the
app does not have (drafts, review, write-back, accuracy, changes, users, source), answers 404 and its
buttons are hidden by override.js/css, so intelgraph's app.js is used unchanged. The map shows page
titles and code structure to everyone who can open the app, whatever their Confluence permissions.
"""
from __future__ import annotations

import os
import re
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


def register_map(app: FastAPI, handle) -> None:
    from intelgraph.ui import STATIC, View
    cached: list = [None, None]  # [store, view]; the handle reopens the store when the graph file changes

    def view() -> View:
        try:
            store = handle.get()
        except FileNotFoundError:
            raise HTTPException(404, "no graph published yet")
        if cached[0] is not store:
            cached[:] = [store, View(store)]
        return cached[1]

    @app.get("/map")
    @app.get("/map/")
    def page(request: Request):
        identity(request)
        html = (STATIC / "index.html").read_text()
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
        return JSONResponse({"detail": "not available on this map"}, status_code=404)
