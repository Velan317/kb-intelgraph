"""Opt-in dev fallback: read Confluence with the stored read-only API token when a user has no personal sign-in.

Off unless KB_SHARED_READ=1, and refused at start under per-person access (kb.service; always on in a deployed app), so local
open mode only. Then, with the Settings page's Atlassian
credentials AND at least one configured Confluence space, a read by someone with no personal sign-in goes to the
Confluence Cloud REST API under that one shared account, limited to those spaces. Every user of the app can then
get answers from every page that account sees there, whatever their own rights. A personal sign-in still wins.
Page dicts have the same keys as kb.confluence_connector's, so everything after the fetch is unchanged.
The token, email and site never reach a log line, an error message or a response.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path

import httpx

from kb.confluence_search import collect_pages

log = logging.getLogger("kb.shared_read")
TRANSPORT = None  # tests only: a fake httpx transport
BLOCKS = {"p", "br", "li", "ul", "ol", "tr", "div", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "table"}


OWNERS: dict[str, tuple[float, set[str]]] = {}  # sha256(access token) -> (valid until, owner's lower-cased email and account id)


async def token_owner(token) -> set[str]:
    """Who an Atlassian access token belongs to (GET /me, needs read:me); empty when that cannot be told, so callers fail closed.
    Cached 5 minutes under a hash of the token. The token never reaches a log line."""
    at = token.get("access_token") if isinstance(token, dict) else None
    if not isinstance(at, str) or not at:
        return set()
    key, now = hashlib.sha256(at.encode()).hexdigest(), time.time()
    if (hit := OWNERS.get(key)) and hit[0] > now:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=10, transport=TRANSPORT) as cl:
            r = await cl.get("https://api.atlassian.com/me", headers={"Authorization": f"Bearer {at}", "Accept": "application/json"})
        r.raise_for_status()
        who = r.json()
        ids = {str(who[k]).lower() for k in ("email", "account_id") if who.get(k)}
    except (httpx.HTTPError, ValueError, AttributeError) as exc:  # AttributeError: a reply that is not an object
        log.warning("token owner lookup failed: %s", type(exc).__name__)
        return set()
    for k in [k for k, (until, _) in OWNERS.items() if until < now]:
        del OWNERS[k]
    if ids:
        OWNERS[key] = (now + 300, ids)
    return ids


def enabled() -> bool:
    return os.environ.get("KB_SHARED_READ") == "1"


def personal_sign_in(token_file: Path) -> bool:
    try:
        return bool(json.loads(Path(token_file).read_text()).get("tokens"))
    except (OSError, ValueError, AttributeError):
        return False


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in BLOCKS:
            self.out.append("\n")

    def handle_endtag(self, tag):
        self.handle_starttag(tag, ())

    def handle_data(self, data):
        self.out.append(data)

    def unknown_decl(self, data):  # <![CDATA[ code macro bodies ]]>
        if data.startswith("CDATA["):
            self.out.append(data[6:])


def storage_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    p.close()
    return re.sub(r"\n\s*\n+", "\n\n", "".join(p.out)).strip()


class _NoSite(logging.Filter):
    """httpx logs every request URL at INFO, and the URL holds the site address: drop those lines."""
    def __init__(self, host: str):
        super().__init__()
        self.host = host

    def filter(self, record: logging.LogRecord) -> bool:
        return self.host not in record.getMessage()


class Reader:
    def __init__(self, site: str, email: str, token: str, spaces: list[str]):
        self.site, self.spaces = site, spaces
        httpx_log = logging.getLogger("httpx")  # only once the fallback is in use: nothing changes while it is off
        host = site.split("//", 1)[-1]
        if not any(isinstance(f, _NoSite) and f.host == host for f in httpx_log.filters):  # a Reader is built per read: add once
            httpx_log.addFilter(_NoSite(host))
        self._auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self.scope = "space in (" + ",".join(f'"{s}"' for s in spaces) + ")"

    @classmethod
    def from_store(cls, store) -> "Reader | None":
        """None unless the switch is on and the stored Atlassian site, email, token and spaces all exist."""
        if not enabled():
            return None
        try:
            cfg = store.config()
            a, spaces, token = cfg.get("atlassian"), cfg.get("confluence", {}).get("spaces"), store.token("atlassian")
        except Exception as exc:  # secret scope unreachable: no fallback, the caller falls back to sign-in
            log.warning("shared read unavailable: %s", type(exc).__name__)
            return None
        return cls(a["url"], a["email"], token, spaces) if a and spaces and token else None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.site, headers={"Authorization": self._auth, "Accept": "application/json"},
                                 timeout=20, transport=TRANSPORT)

    async def _page(self, cl: httpx.AsyncClient, pid: str, match: str, hit: dict | None = None) -> dict | None:
        """One page with its text, or None: not in the configured spaces, gone, or not readable by the account."""
        if not str(pid).isdigit():
            return None
        r = await cl.get(f"/wiki/rest/api/content/{pid}", params={"expand": "body.storage,space,version"})
        if r.status_code in (403, 404):
            return None
        r.raise_for_status()
        j = r.json()
        if (j.get("space") or {}).get("key") not in self.spaces:
            return None
        v, webui = j.get("version") or {}, (j.get("_links") or {}).get("webui", "")
        page = {"id": str(pid), "title": j.get("title", str(pid)), "space": j["space"].get("name"),
                "url": f"{self.site}/wiki{webui}" if webui else None, "match": match,
                "body": storage_to_text(((j.get("body") or {}).get("storage") or {}).get("value", ""))}
        if hit is not None:
            return page | {"updated": hit.get("lastModified")}
        return page | {k: x for k, x in (("status", j.get("status")), ("modified", v.get("when")), ("version", v.get("number"))) if x}

    async def search(self, q: str, n: int, tok: Path) -> dict:
        async with self._client() as cl:
            async def find(cql: str, limit: int) -> dict:
                r = await cl.get("/wiki/rest/api/search", params={"cql": f"{self.scope} AND {cql}", "limit": limit})
                r.raise_for_status()
                j = r.json()
                return {"data": {"totalSize": j.get("totalSize", 0), "results": [h for h in j.get("results", []) if "content" in h]}}

            async def body(hit: dict) -> dict | None:
                return await self._page(cl, hit["content"]["id"], hit["_match"], hit)
            out = await collect_pages(q, n, find, body)
        return {"site": self.site, **out, "pages": [p for p in out["pages"] if p]}

    async def by_ids(self, ids: list[str], tok: Path) -> list[dict]:
        async with self._client() as cl:
            pages = [await self._page(cl, pid, "graph") for pid in ids]
        return [p for p in pages if p]
