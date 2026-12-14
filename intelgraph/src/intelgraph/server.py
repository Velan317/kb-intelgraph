"""The central server: one process, one port, for a team and their agents.

  /mcp            MCP (streamable HTTP) for agents: LangGraph, Claude Code, any MCP client
  /api/...        the same operations as JSON over HTTP (OpenAPI at /openapi.json)
  /hooks/<source> webhooks from GitHub, Jira, Confluence, Jenkins, Gerrit, Slack
  /               the map, for people (open /?token=... once; a cookie keeps you signed in)
  /healthz        liveness, no auth

Every request except webhooks and /healthz needs a person's token (intelgraph user add) or the
shared INTELGRAPH_TOKEN. Webhooks are verified by their own signatures. A background worker
applies webhook updates, polls sources without webhooks, and rebuilds everything nightly.
Run behind HTTPS (a reverse proxy) in production: tokens travel in headers and cookies.
"""
import contextlib
import json
import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from . import mcp_server, webhooks
from .api import ROUTES, App, openapi
from .jobs import Jobs
from .ui import ASSETS, STATIC
from .users import Users

MAX_BODY = 1 << 20          # 1 MB for API calls and webhooks
MAX_TRACE = 64 << 20        # runtime traces can be large
SIGN_IN = ("intelgraph: open /?token=<your token> once in this browser, or send "
           "'Authorization: Bearer <token>' from code.")


def _token(scope_headers: dict, cookies: dict) -> tuple[str, bool]:
    auth = scope_headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), False
    return cookies.get("ig_token", ""), True


async def _read(request: Request, limit: int) -> bytes | None:
    """The body, or None if it exceeds `limit`: counted as it streams, so a lying or missing
    Content-Length (chunked upload) cannot make the server buffer an unbounded body."""
    try:
        if int(request.headers.get("content-length") or 0) > limit:
            return None
    except ValueError:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return body


def create_app(cfg: dict, start_jobs: bool = True) -> Starlette:
    users = Users(cfg["server"].get("users"), os.environ.get("INTELGRAPH_TOKEN", ""))
    if not users.enabled():
        raise SystemExit("no users: run `intelgraph user add NAME --config ...` or set INTELGRAPH_TOKEN")
    jobs = Jobs(cfg)
    app = App(cfg["db"], cfg, jobs)
    from mcp.server.transport_security import TransportSecuritySettings
    mcp = mcp_server.build(app, stateless_http=True, json_response=True, streamable_http_path="/mcp",
                           # the token is the protection here; the server is reached by its real host name
                           transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    mcp_asgi = mcp.streamable_http_app()

    def user_of(request: Request) -> tuple[dict | None, bool]:
        token, by_cookie = _token({k.lower(): v for k, v in request.headers.items()}, request.cookies)
        return users.check(token), by_cookie

    async def api(request: Request) -> Response:
        user, by_cookie = user_of(request)
        if not user:
            return JSONResponse({"error": "missing or bad token"}, 401)
        path = request.url.path
        if path in ("/api/jobs", "/api/export"):
            if "admin" not in user["roles"]:
                return JSONResponse({"error": "needs the admin role"}, 403)
            if path == "/api/jobs":
                return JSONResponse(jobs.status())
            return await run_in_threadpool(_export, app)
        if request.method == "POST":
            if by_cookie and request.headers.get("x-intelgraph") != "1":  # cookie auth: block cross-site forms
                return JSONResponse({"error": "missing X-Intelgraph header"}, 403)
            limit = MAX_TRACE if path == "/api/traces" else MAX_BODY
            raw = await _read(request, limit)
            if raw is None:
                return JSONResponse({"error": "body too large"}, 413)
            try:
                args = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return JSONResponse({"error": "body must be JSON"}, 400)
            if not isinstance(args, dict):
                return JSONResponse({"error": "body must be a JSON object"}, 400)
        else:
            args = dict(request.query_params)
        try:
            out = await run_in_threadpool(app.call, request.method, path, args, user)
        except LookupError as e:
            return JSONResponse({"error": f"unknown {e}"}, 404)
        except PermissionError as e:
            return JSONResponse({"error": str(e)}, 403)
        except (ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, 400)
        return Response(json.dumps(out, default=str), media_type="application/json")

    async def hook(request: Request) -> Response:
        body = await _read(request, MAX_BODY)
        if body is None:
            return JSONResponse({"error": "body too large"}, 413)
        code, out = webhooks.handle(request.path_params["source"], dict(request.headers), body,
                                    dict(request.query_params), cfg, jobs)
        return JSONResponse(out, code)

    async def page(request: Request) -> Response:
        token = request.query_params.get("token")
        if request.url.path == "/" and token:
            if not users.check(token):
                return PlainTextResponse("bad token", 403)
            r = RedirectResponse("/", 303)
            secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
            r.set_cookie("ig_token", token, httponly=True, samesite="strict", secure=secure, max_age=30 * 86400)
            return r
        if not user_of(request)[0]:
            return PlainTextResponse(SIGN_IN, 401)
        f = STATIC / ASSETS[request.url.path]
        ctype = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}.get(f.suffix, "application/octet-stream")
        return Response(f.read_bytes(), media_type=ctype + "; charset=utf-8", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:"})

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "built_at": app.store.get_meta("built_at"), "source_errors": json.loads(app.store.get_meta("source_errors", "{}") or "{}"), "running": jobs.running})

    async def spec(request: Request) -> Response:
        return JSONResponse(openapi(str(request.base_url).rstrip("/")))

    async def mcp_auth(scope, receive, send):
        """MCP requests run as the token's user: their access list and roles apply to every tool."""
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            cookies = dict(c.strip().split("=", 1) for c in headers.get("cookie", "").split(";") if "=" in c)
            user = users.check(_token(headers, cookies)[0])
            if not user:
                await JSONResponse({"error": "missing or bad token"}, 401)(scope, receive, send)
                return
            tok = mcp_server.CURRENT_USER.set(user)
            try:
                await mcp_asgi(scope, receive, send)
            finally:
                mcp_server.CURRENT_USER.reset(tok)
            return
        await mcp_asgi(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_):
        if start_jobs:
            jobs.start()
        async with mcp.session_manager.run():
            yield
        jobs.stop()
        app.close()

    api_paths = sorted({r[1] for r in ROUTES} | {"/api/jobs", "/api/export"})
    routes = [Route("/healthz", health), Route("/openapi.json", spec),
              Route("/hooks/{source}", hook, methods=["POST"])]
    routes += [Route(p, api, methods=["GET", "POST"]) for p in api_paths]
    routes += [Route(p, page) for p in ASSETS]
    routes += [Mount("/", app=mcp_auth)]
    star = Starlette(routes=routes, lifespan=lifespan)
    star.state.app, star.state.jobs, star.state.users = app, jobs, users
    return star


def _export(app: App) -> Response:
    """A consistent copy of the whole graph (for CI impact comments). Admin only: it bypasses
    access lists, so give CI its own admin token and nothing else."""
    import sqlite3
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        dst = sqlite3.connect(Path(d) / "graph.db")
        with app.lock:
            app.store.db.backup(dst)
        dst.close()
        data = (Path(d) / "graph.db").read_bytes()
    return Response(data, media_type="application/vnd.sqlite3",
                    headers={"Content-Disposition": "attachment; filename=graph.db"})


def run(cfg: dict) -> None:
    import uvicorn
    srv = cfg["server"]
    if srv["host"] not in ("127.0.0.1", "localhost"):
        print("intelgraph: serving beyond localhost; put it behind HTTPS", flush=True)
    Path(cfg["db"]).parent.mkdir(parents=True, exist_ok=True)
    uvicorn.run(create_app(cfg), host=srv["host"], port=int(srv["port"]), log_level="info",
                proxy_headers=True, forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"))
