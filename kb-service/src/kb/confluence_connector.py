"""Live M1 source: the KB's own MCP client to Atlassian's remote
MCP server (mcp.atlassian.com). Read-only — only searchConfluence,
getConfluenceContent and (for the live ticket search, when the person's
sign-in includes Jira) searchJiraIssuesUsingJql are ever called.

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
# Least privilege: the KB only reads. No write/delete scopes are ever requested. The two Jira scopes let a person's own
# sign-in list their Jira projects (the map) and run the live ticket search; names from Atlassian's published MCP metadata.
JIRA_SCOPES = "read:jira:agent-interface search:jira:agent-interface"
READ_ONLY_SCOPES = f"read:me read:account offline_access read:confluence:agent-interface search:confluence:agent-interface {JIRA_SCOPES}"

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
    # A deployed service (Databricks Apps sets DATABRICKS_APP_NAME), or any per-person mode (kb.web_map.per_person), must never
    # open a browser or wait on a localhost callback: that would hang the request, or sign in someone else's account on the host.
    from kb.web_map import per_person
    return not (os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("KB_NONINTERACTIVE") or per_person())


NO_SCOPE = "not searched: no space or project is both open on the Settings page and visible to this person's sign-in"
NO_SITE = "not searched: this person's sign-in has no access to the Atlassian site set on the Settings page"


def _live_scope():
    """Per-person mode: (site, spaces, projects) the asking person's rule allows live searches on (kb.web_map.RULE's .live: their
    own spaces and projects that the admin also opened); None = no live search. Open mode: False = as before (first site, no cap)."""
    from kb import web_map
    if not web_map.per_person():
        return False
    return getattr(web_map.RULE.get(), "live", None)


def _site(resources: list[dict], scope) -> dict | None:
    """The site to read: open mode the first, per person only the one set on the Settings page (None: no match, no read)."""
    if scope is False:
        return resources[0]
    return next((r for r in resources if scope and scope[0] and str(r.get("url", "")).rstrip("/").lower() == scope[0]), None)


def _hit(h: dict) -> dict:
    """A search hit in the shape the rest reads (content.id/title/space/_links, resultGlobalContainer). Atlassian's search
    now returns it flat (id, title, url, spaceKey, spaceName); the older nested shape passes through. Seen live 2026-12-23."""
    if "content" in h:
        return h
    return h | {"content": {"id": str(h["id"]), "title": h.get("title", ""), "space": {"key": h.get("spaceKey")},
                            "_links": {"webui": h.get("url", "")}},
                "resultGlobalContainer": {"title": h.get("spaceName", ""), "displayUrl": f"/spaces/{h.get('spaceKey', '')}"}}


def _space_key(hit: dict) -> str | None:
    """A search hit's space key: content.space.key, else the container's /spaces/<KEY> address; None when neither says."""
    key = ((hit.get("content") or {}).get("space") or {}).get("key")
    url = str((hit.get("resultGlobalContainer") or {}).get("displayUrl") or "")
    return key or (url.split("/spaces/", 1)[1].split("/")[0] if "/spaces/" in url else None)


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
    print(f"\nOpen this URL to authorize the KB service:\n{url}\n", flush=True)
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
            self.wfile.write(b"KB service authorized. You can close this tab.")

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
            client_name="KB service",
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
    scope = _live_scope()
    if scope is not False and not (scope and scope[1]):
        return {"pages": [], "note": NO_SCOPE}
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return await _fetch_pages_once(requirement, max_pages, token_file, scope)
        except BaseException as exc:
            if attempt == FETCH_ATTEMPTS or not _is_transient(exc):
                raise
            await asyncio.sleep(attempt)  # 1 s, then 2 s


async def _fetch_pages_once(requirement: str, max_pages: int, token_file: Path, scope=False) -> dict:
    """Live: the three CQL passes (kb.confluence_search), then each chosen page's full body. Per person (scope, see
    _live_scope): only on the Settings page's site, every pass limited to the person's allowed spaces, and a hit from any
    other space dropped before it is ranked or its body read."""
    async with streamable_http_client(MCP_URL, http_client=create_mcp_http_client(auth=_auth(token_file))) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            resources = _payload(await session.call_tool("getAccessibleAtlassianResources", {}))
            site = _site(resources["data"]["resources"], scope)
            if site is None:
                return {"pages": [], "note": NO_SITE}
            cloud_id = site["cloudId"]

            async def search(cql: str, limit: int) -> dict:
                if scope is not False:
                    cql = "space in (" + ",".join(f'"{k}"' for k in sorted(scope[1])) + f") AND {cql}"  # keys validated by Settings
                got = _payload(await session.call_tool("searchConfluence", {"cloudId": cloud_id, "cql": cql, "limit": limit}))
                got["data"]["results"] = [_hit(h) for h in got["data"]["results"]]
                if scope is not False:
                    got["data"]["results"] = [h for h in got["data"]["results"] if _space_key(h) in scope[1]]
                return got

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
    scope = _live_scope()
    if not page_ids or scope is None:
        return []
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return await _fetch_by_ids_once(page_ids, token_file, scope)
        except BaseException as exc:
            if attempt == FETCH_ATTEMPTS or not _is_transient(exc):
                raise
            await asyncio.sleep(attempt)


async def _fetch_by_ids_once(page_ids: list[str], token_file: Path, scope=False) -> list[dict]:
    """The ids come from the map under the person's rule; per person they are read only on the Settings page's site."""
    async with streamable_http_client(MCP_URL, http_client=create_mcp_http_client(auth=_auth(token_file))) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            site = _site(_payload(await session.call_tool("getAccessibleAtlassianResources", {}))["data"]["resources"], scope)
            if site is None:
                return []
            out = []
            for pid in page_ids:
                result = await session.call_tool("getConfluenceContent", {"cloudId": site["cloudId"], "content_id": pid,
                                                                          "detail": "full", "content_format": "markdown"})
                if result.is_error:  # no permission or deleted: not this user's evidence
                    continue
                full = _payload(result)
                data = full.get("data", full)
                webui = (data.get("_links") or {}).get("webui", "")
                out.append({"id": str(pid), "title": data.get("title", str(pid)), "url": site["url"] + "/wiki" + (webui or f"/pages/viewpage.action?pageId={pid}"),  # the read no longer returns a link
                            "match": "graph", "body": _extract_body(full), **_trust_facts(data)})
            return out


TICKETS = 50  # tickets one live text search reads (summary + description, memory only)
NO_JIRA = "not searched: no stored Atlassian sign-in for this person"
OLD_SIGN_IN = "not searched: this person's Atlassian sign-in predates Jira access; sign out and sign in again to include Jira"


async def search_tickets(words: list[str], token_file: Path) -> tuple[list[dict], str | None]:
    """Live ticket text search under the person's own token (searchJiraIssuesUsingJql, `text ~` per word, OR-ed): ->
    ([{"key", "text"}], note). The text is summary + description, for ranking in this request only. No token, a token
    granted without the Jira search scope (signed in before JIRA_SCOPES were asked for) or a refused search: [] and a note,
    never another key. ponytail: untested against a real site; the result shape is read defensively."""
    # Never a sign-in from here: no stored token for this person, or one whose granted scope (space-separated, as the
    # token response gives it) lacks the Jira search scope, ends here with a note, before any client is built (so no
    # browser, no connection), whatever the interactive setting. A token that states no scope at all is tried: Atlassian decides.
    try:
        tokens = json.loads(token_file.read_text()).get("tokens") or {}
        signed, granted = bool(tokens.get("access_token")), tokens.get("scope")
    except (OSError, ValueError, AttributeError):
        signed, granted = False, None
    if not words:
        return [], None
    if not signed:
        return [], NO_JIRA
    if isinstance(granted, str) and "search:jira:agent-interface" not in granted.split():
        return [], OLD_SIGN_IN
    scope = _live_scope()  # per person: only the person's projects the admin listed on the Settings page (project keys)
    if scope is not False and not (scope and scope[2]):
        return [], NO_SCOPE
    jql = " OR ".join(f'text ~ "{w}"' for w in words if w.replace("_", "").replace("-", "").isalnum())
    if scope is not False:
        jql = "project in (" + ",".join(f'"{k}"' for k in sorted(scope[2])) + f") AND ({jql})"  # keys validated by Settings
    # A refresh that fails mid-request raises SignInRequired (the fetch notes it) instead of starting a sign-in.
    auth = _auth(token_file, redirect_handler=_refuse_sign_in)
    async with streamable_http_client(MCP_URL, http_client=create_mcp_http_client(auth=auth)) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            site = _site(_payload(await session.call_tool("getAccessibleAtlassianResources", {}))["data"]["resources"], scope)
            if site is None:
                return [], NO_SITE
            result = await session.call_tool("searchJiraIssuesUsingJql", {
                "cloudId": site["cloudId"], "jql": jql, "maxResults": TICKETS, "fields": ["summary", "description"],
                "view": "full"})  # the default view drops the description (seen live 2026-12-23)
            if result.is_error:
                return [], "ticket search refused for this person's sign-in; if it predates Jira access, sign in again to include Jira"
            got = _payload(result)
    issues = (got.get("data") or got).get("issues", [])
    return [{"key": i["key"], "text": f"{(i.get('fields') or {}).get('summary') or ''}\n{(i.get('fields') or {}).get('description') or ''}"}
            for i in issues if i.get("key") and (scope is False or str(i["key"]).rsplit("-", 1)[0] in scope[2])], None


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
