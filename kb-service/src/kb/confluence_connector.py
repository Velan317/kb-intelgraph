"""Live M1 source: the KB's own MCP client to Atlassian's remote
MCP server (mcp.atlassian.com). Read-only — only searchConfluence and
getConfluenceContent are ever called.

Auth: OAuth 2.1 + PKCE with dynamic client registration, done once in the
browser (`python confluence_mcp.py login`). Tokens are kept outside the repo
per user: ~/.kb-rag-demo/oauth.json for the demo, or one file per user
(token_file=) so each fetch runs under that person's own Confluence grant
and can never return a page they cannot open. Mode 0600, refreshed by the SDK.

    # ponytail: one MCP session per query (≈1-2 s handshake); keep a
    # long-lived session if query latency matters.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import webbrowser
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx2
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from kb.confluence_search import collect_pages, requirement_to_cql, requirement_to_terms  # noqa: F401 - re-exported

MCP_URL = "https://mcp.atlassian.com/v2/mcp"
CALLBACK_PORT = 8766
STATE_FILE = Path.home() / ".kb-rag-demo" / "oauth.json"
# Least privilege: the KB only reads. No write/delete scopes are ever requested.
READ_ONLY_SCOPES = "read:me read:account offline_access read:confluence:agent-interface search:confluence:agent-interface"

class FileTokenStorage(TokenStorage):
    def __init__(self, path: Path = STATE_FILE):
        self._path = path

    def _load(self) -> dict:
        return json.loads(self._path.read_text()) if self._path.exists() else {}

    def _save(self, key: str, value: dict) -> None:
        data = self._load()
        data[key] = value
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data))
        os.chmod(self._path, 0o600)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._load().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._save("tokens", tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._load().get("client")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._save("client", client_info.model_dump(mode="json", exclude_none=True))


class SignInRequired(RuntimeError):
    """The user's Atlassian token is missing, expired or revoked, and there is nobody at this machine
    to sign in: the caller must obtain a fresh token for the user (server/Databricks Apps mode)."""


def _interactive() -> bool:
    # A deployed service (Databricks Apps sets DATABRICKS_APP_NAME) must never open a browser or wait
    # on a localhost callback: that would hang the request until the platform times it out.
    return not (os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("KB_NONINTERACTIVE"))


async def _refuse_sign_in(url: str) -> None:
    raise SignInRequired("Atlassian sign-in required for this user; pass a valid token")


def narrow_scope(url: str) -> str:
    # The SDK always requests the server's full scope list (read/write/delete
    # across every Atlassian product). Narrow it here, at consent, so the
    # token itself can only read — enforced by Atlassian, not by our code.
    parts = urlparse(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    query["scope"] = READ_ONLY_SCOPES
    return parts._replace(query=urlencode(query)).geturl()


async def _open_browser(url: str) -> None:
    url = narrow_scope(url)
    print(f"\nOpen this URL to authorize the KB RAG demo:\n{url}\n", flush=True)
    webbrowser.open(url)


def _wait_for_callback() -> AuthorizationCodeResult:
    got: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlparse(self.path).query)
            if "code" in q:
                got.update(code=q["code"][0], state=q.get("state", [None])[0], iss=q.get("iss", [None])[0])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"KB RAG demo authorized. You can close this tab.")

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
    while "code" not in got:
        server.handle_request()
    server.server_close()
    return AuthorizationCodeResult(**got)


async def _callback() -> AuthorizationCodeResult:
    return await asyncio.to_thread(_wait_for_callback)


# Sign-in hooks for one request ({"redirect_handler", "callback_handler", "redirect_uri"}), set by a web
# console that cannot open a browser; unset (the default) leaves every caller exactly as before.
SIGN_IN: ContextVar[dict | None] = ContextVar("kb_sign_in", default=None)


def _auth(token_file: Path = STATE_FILE, redirect_handler=None, callback_handler=None, redirect_uri: str | None = None) -> OAuthClientProvider:
    hooks = SIGN_IN.get() or {}
    redirect_handler = redirect_handler or hooks.get("redirect_handler")
    callback_handler = callback_handler or hooks.get("callback_handler")
    redirect_uri = redirect_uri or hooks.get("redirect_uri")
    return OAuthClientProvider(
        server_url=MCP_URL,
        client_metadata=OAuthClientMetadata(
            client_name="KB RAG live demo",
            redirect_uris=[redirect_uri or f"http://localhost:{CALLBACK_PORT}/callback"],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
            scope=READ_ONLY_SCOPES,
        ),
        storage=FileTokenStorage(token_file),
        redirect_handler=redirect_handler or (_open_browser if _interactive() else _refuse_sign_in),
        callback_handler=callback_handler or _callback,
    )


def _payload(result) -> dict:
    if result.is_error:
        raise RuntimeError(" ".join(getattr(c, "text", "") for c in result.content)[:500])
    text = "".join(getattr(c, "text", "") for c in result.content)
    return json.loads(text)


FETCH_ATTEMPTS = 3


def _is_transient(exc: BaseException) -> bool:
    """A dropped/refused connection, possibly wrapped in anyio's ExceptionGroup.
    Auth, permission and tool errors are not transient and are never retried."""
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_transient(e) for e in exc.exceptions)
    return isinstance(exc, httpx2.TransportError)


async def fetch_pages(requirement: str, max_pages: int = 10, token_file: Path = STATE_FILE) -> dict:
    """Live fetch with bounded retry: a single network blip from the remote MCP
    server used to fail the whole query (seen live mid-evaluation)."""
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return await _fetch_pages_once(requirement, max_pages, token_file)
        except BaseException as exc:
            if attempt == FETCH_ATTEMPTS or not _is_transient(exc):
                raise
            await asyncio.sleep(attempt)  # 1 s, then 2 s


async def _fetch_pages_once(requirement: str, max_pages: int, token_file: Path) -> dict:
    """Live: the three CQL passes (kb.confluence_search), then each chosen page's full body."""
    async with streamable_http_client(MCP_URL, http_client=create_mcp_http_client(auth=_auth(token_file))) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            resources = _payload(await session.call_tool("getAccessibleAtlassianResources", {}))
            site = resources["data"]["resources"][0]
            cloud_id = site["cloudId"]

            async def search(cql: str, limit: int) -> dict:
                return _payload(await session.call_tool("searchConfluence", {"cloudId": cloud_id, "cql": cql, "limit": limit}))

            async def body(hit: dict) -> dict:
                c = hit["content"]
                full = _payload(
                    await session.call_tool(
                        "getConfluenceContent",
                        {"cloudId": cloud_id, "content_id": c["id"], "detail": "full", "content_format": "markdown"},
                    )
                )
                return {
                    "id": c["id"],
                    "title": c["title"],
                    "space": hit["resultGlobalContainer"]["title"],
                    "url": site["url"] + "/wiki" + c["_links"]["webui"],
                    "updated": hit.get("lastModified"),
                    "match": hit["_match"],
                    "body": _extract_body(full),
                }

            return {"site": site["url"], **await collect_pages(requirement, max_pages, search, body)}


async def fetch_by_ids(page_ids: list[str], token_file: Path = STATE_FILE) -> list[dict]:
    """Pages by id (the ones intelgraph located), live under the user's own token. A page the
    user may not open, or that no longer exists, is simply absent: Confluence decides."""
    if not page_ids:
        return []
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return await _fetch_by_ids_once(page_ids, token_file)
        except BaseException as exc:
            if attempt == FETCH_ATTEMPTS or not _is_transient(exc):
                raise
            await asyncio.sleep(attempt)


async def _fetch_by_ids_once(page_ids: list[str], token_file: Path) -> list[dict]:
    async with streamable_http_client(MCP_URL, http_client=create_mcp_http_client(auth=_auth(token_file))) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            site = _payload(await session.call_tool("getAccessibleAtlassianResources", {}))["data"]["resources"][0]
            out = []
            for pid in page_ids:
                result = await session.call_tool("getConfluenceContent", {"cloudId": site["cloudId"], "content_id": pid,
                                                                          "detail": "full", "content_format": "markdown"})
                if result.is_error:  # no permission or deleted: not this user's evidence
                    continue
                full = _payload(result)
                data = full.get("data", full)
                webui = (data.get("_links") or {}).get("webui", "")
                out.append({"id": str(pid), "title": data.get("title", str(pid)), "url": site["url"] + "/wiki" + webui if webui else None,
                            "match": "graph", "body": _extract_body(full), **_trust_facts(data)})
            return out


def _trust_facts(data: dict) -> dict:
    """What the page read already returns about the page's standing (kb.page_trust): its status, and when and
    by which version it was last saved. Labels are not in this response; they would need one more call per page."""
    version = (data.get("metadata") or {}).get("version") or {}
    return {k: v for k, v in (("status", data.get("status")), ("modified", version.get("createdAt")),
                              ("version", version.get("number"))) if v}


def _extract_body(full: dict) -> str:
    data = full.get("data", full)
    body = data.get("body")
    if isinstance(body, dict):
        return body.get("value") or body.get("markdown", {}).get("value", "") or ""
    return body or ""


if __name__ == "__main__":
    if sys.argv[1:] == ["login"]:
        out = asyncio.run(fetch_pages("payment architecture", max_pages=2))
        print("login OK —", out["site"], "—", [p["title"] for p in out["pages"]], [len(p["body"]) for p in out["pages"]])
    else:
        print(json.dumps(asyncio.run(fetch_pages(" ".join(sys.argv[1:]) or "payment"))["pages"], indent=1)[:3000])
