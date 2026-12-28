"""/map: intelgraph's read-only graph page, served by the KB service over its own graph file.

Only the read routes the page needs exist, under /map/api/. Everything that writes, or needs data the
app does not have (drafts, review, write-back, accuracy, changes, users, source), answers 404 and its
buttons are hidden by override.js/css, so intelgraph's app.js is used unchanged.

On a deployed app (DATABRICKS_APP_NAME set) every route runs under an intelgraph access list (query.ALLOW):
pages and tickets are invisible unless an admin opened their source on the Settings page, and the same
list is applied to search, paths, details, cards and link evidence. If Settings cannot be read, they stay
hidden. Locally (no DATABRICKS_APP_NAME) everything is shown.

Per person (always on a deployed app; locally with KB_PERSON_ACCESS=1): every /map/api/ route runs under the
caller's own list instead: the Confluence spaces and Jira projects their own Atlassian sign-in can see, and the
repositories their own code-host token (a personal access token saved in the console) can read, intersected
with what the admin opened. No credential, a failed or slow lookup = nothing from that source. Never the
service's token. The list is space/project/repository level; on top of it, every Confluence page and Jira issue a map
response would show is confirmed under the person's own token first (CQL `id in (...)` / JQL `key in (...)`, batched,
cached 5 minutes per person, bounded per request): unconfirmed = hidden. app.state.graph_allow_for(user) hands the same
per-person rule to other callers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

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


def person(raw) -> str:
    """The one spelling of an identity (stripped, lower-case): every token file name, cache key, admin check, token-owner
    comparison and audit hash is made from it, so they cannot disagree."""
    return str(raw or "").strip().lower()


def forwarded(request: Request) -> str:
    """The caller's Databricks login. Trust assumption: on a deployed app the Databricks Apps proxy sets X-Forwarded-Email /
    X-Forwarded-User and strips any copy the client sent; nothing here can tell a forged header from a real one."""
    return person(request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-user"))


def identity(request: Request) -> str:
    """The Databricks login forwarded by the Apps proxy. KB_DEV_IDENTITY is for local screenshots only."""
    who = forwarded(request) or ("" if os.environ.get("DATABRICKS_APP_NAME") else person(os.environ.get("KB_DEV_IDENTITY")))  # never in a deployed app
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


PERSON_TTL = 300.0  # seconds one person's looked-up spaces, projects and repositories are reused; process memory only
LOOKUP_TIMEOUT = 20.0  # seconds per source for one person's lookup; slower = nothing from that source
LOOKUP_PAGES = 20  # pages per listing (250 spaces, 100 projects, 100 repositories each); a cut list only hides more
VIEWS = 16  # map views kept, one per distinct access list
TRANSPORT = None  # tests only: a fake httpx transport for the code host
NOTHING = ("none:",)
CONFIRM_MAX = 500  # page and issue ids one map request confirms live; the rest stay hidden until a later request confirms them
CONFIRM_BATCH = 50  # ids per CQL / JQL search
CONFIRM_CALLS = 24  # searches per request (a failed batch is split in two and asked again, within this)
ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
# The rule of the person a request is for: set by the console and /api/read before the read, so the fetch's graph lookups,
# vector picks and live searches (kb.service._fetch) run under it. Unset: nothing per person (app.state.request_rule).
RULE: ContextVar = ContextVar("kb_person_rule", default=None)


def per_person() -> bool:
    return bool(os.environ.get("DATABRICKS_APP_NAME")) or os.environ.get("KB_PERSON_ACCESS") == "1"


def code_token_file(token_file: Path) -> Path:
    """A person's code-host token: beside their Atlassian token file, same folder (0700), same name rule."""
    return Path(token_file).with_suffix(".code.json")


def person_list(store, config: dict, spaces, projects, repos) -> tuple[str, ...]:
    """The access list of one person: their own spaces, projects and repositories (by the repo node's GitHub
    name), only where the admin's list (access_list) also allows. A repo with no GitHub name is never shown."""
    bound = access_list(store, config)
    mine = {f"confluence:{k}" for k in spaces} | {f"jira:{k}" for k in projects}
    for acl, attrs in store.db.execute("SELECT acl, attrs FROM nodes WHERE kind = 'repo'"):
        remote = str(json.loads(attrs or "{}").get("remote") or "").lower()
        if acl and remote and remote in repos:
            mine.add(acl)
    return NOTHING + tuple(sorted(a for a in mine if any(a == b or (b.endswith(":") and a.startswith(b)) for b in bound)))


@asynccontextmanager
async def _atlassian(token_file: Path):
    """call(tool, args) -> payload, on one MCP session under the person's own token. Never starts a sign-in."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
    from kb import confluence_connector as cc

    async def no_callback():
        raise cc.SignInRequired("no sign-in during an access lookup")
    auth = cc._auth(token_file, redirect_handler=cc._refuse_sign_in, callback_handler=no_callback)
    async with streamable_http_client(cc.MCP_URL, http_client=create_mcp_http_client(auth=auth)) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()

            async def call(tool: str, args: dict) -> dict:
                return cc._payload(await session.call_tool(tool, args))
            yield call


async def _cloud(call, site: str) -> str | None:
    """The cloud id of the graph's site among the token's sites; None when the token is for other sites only."""
    resources = (await call("getAccessibleAtlassianResources", {}))["data"]["resources"]
    return next((r["cloudId"] for r in resources if str(r.get("url", "")).rstrip("/").lower() == site), None) if site else None


async def opened_items(call, site: str, ids, jira: bool = True) -> set[str]:
    """The node ids among ids (conf:<page id>, jira:<issue key>) the token's owner can open on the graph's site: one CQL
    `id in (...)` / JQL `key in (...)` search per batch, never a body. Only ids asked for count. A failed batch is split in two
    and asked again within CONFIRM_CALLS (JQL refuses a whole batch for one key it cannot see); what fails stays unconfirmed.
    jira False (a sign-in granted without the Jira search scope): no issue is confirmed."""
    cloud = await _cloud(call, site)
    if not cloud:
        return set()
    budget = [CONFIRM_CALLS]

    async def check(prefix: str, part: list[str]) -> set[str]:
        if not part or budget[0] <= 0:
            return set()
        budget[0] -= 1
        try:
            if prefix == "conf:":
                d = (await call("searchConfluence", {"cloudId": cloud, "cql": f"id in ({','.join(part)})", "limit": len(part)}))["data"]
                got = {str((h.get("content") or h).get("id")) for h in d["results"]}  # nested (older) or flat (seen live 2026-12-23) hits
            else:
                d = await call("searchJiraIssuesUsingJql", {"cloudId": cloud, "jql": f"key in ({','.join(part)})",
                                                            "maxResults": len(part), "fields": ["summary"]})
                got = {str(i.get("key")) for i in (d.get("data") or d).get("issues", [])}
        except Exception as exc:  # refused, unknown tool, odd reply: split, or nothing from this batch
            if len(part) == 1:
                return set()
            log.warning("page check: a %s batch failed (%s); asking in halves", prefix[:-1], type(exc).__name__)
            return set().union(*await asyncio.gather(check(prefix, part[:len(part) // 2]), check(prefix, part[len(part) // 2:])))
        return {prefix + x for x in got & set(part)}
    pages = [i[5:] for i in ids if i.startswith("conf:") and re.fullmatch(r"[0-9]+", i[5:])]  # validated: they go into CQL / JQL
    keys = [i[5:] for i in ids if jira and i.startswith("jira:") and ISSUE_KEY.fullmatch(i[5:])]
    parts = [("conf:", pages[n:n + CONFIRM_BATCH]) for n in range(0, len(pages), CONFIRM_BATCH)] + \
            [("jira:", keys[n:n + CONFIRM_BATCH]) for n in range(0, len(keys), CONFIRM_BATCH)]
    return set().union(*await asyncio.gather(*(check(p, x) for p, x in parts)))


async def atlassian_keys(call, site: str) -> tuple[frozenset, frozenset]:
    """The Confluence space keys and Jira project keys the token's owner can see on the graph's site. A token
    for another site sees nothing here. Each listing fails on its own: a failure empties that source only."""
    cloud = await _cloud(call, site)
    if not cloud:
        return frozenset(), frozenset()

    async def listing(what: str, page) -> frozenset:
        keys: set[str] = set()
        try:
            state = None
            for _ in range(LOOKUP_PAGES):
                items, state = await page(state)
                keys |= {i["key"] for i in items if isinstance(i, dict) and isinstance(i.get("key"), str) and i["key"]}
                if state is None:
                    break
        except Exception as exc:  # unknown tool, missing scope, odd reply: nothing from this source
            log.warning("access lookup: %s listing failed (%s); none shown", what, type(exc).__name__)
            return frozenset()
        return frozenset(keys)

    async def spaces(cursor):
        d = (await call("executeRead", {"name": "listConfluenceSpaces", "cloudId": cloud,
                                        "inputs": {"limit": 250, **({"cursor": cursor} if cursor else {})}}))["data"]
        nxt = parse_qs(urlparse((d.get("_links") or {}).get("next") or "").query).get("cursor", [None])[0]
        return d["results"], nxt

    async def projects(start):
        d = (await call("executeRead", {"name": "listJiraProjects", "cloudId": cloud,
                                        "inputs": {"startAt": start or 0, "maxResults": 100}}))["data"]
        vals = d["values"]
        return vals, None if d.get("isLast", True) or not vals else (start or 0) + len(vals)
    return await listing("Confluence space", spaces), await listing("Jira project", projects)


def _code_host(token: str) -> tuple[str, httpx.AsyncClient]:
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")  # same variable as intelgraph.github
    return base, httpx.AsyncClient(timeout=10, transport=TRANSPORT, headers={"Authorization": f"Bearer {token}",
                                                                           "Accept": "application/vnd.github+json"})


async def code_login(token: str) -> str | None:
    """The code host's login of the token's owner (GET /user); None when the host does not accept the token."""
    base, client = _code_host(token)
    try:
        async with client as cl:
            r = await cl.get(f"{base}/user")
        r.raise_for_status()
        login = r.json().get("login")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:  # the type only: never the token
        log.warning("code host who-am-i failed (%s)", type(exc).__name__)
        return None
    return login if isinstance(login, str) and login else None


async def code_repos(token: str) -> frozenset:
    """Lower-cased owner/name of every repository the person's own token can read (GitHub REST, paged)."""
    base, client = _code_host(token)
    out: set[str] = set()
    async with client as cl:
        for page in range(1, LOOKUP_PAGES + 1):
            r = await cl.get(f"{base}/user/repos", params={"per_page": 100, "page": page})
            r.raise_for_status()
            batch = r.json()
            out |= {x["full_name"].lower() for x in batch if (x.get("permissions") or {}).get("pull") is True}  # no field: not readable
            if len(batch) < 100:
                break
    return frozenset(out)


def _jira_search_granted(token_file: Path) -> bool:
    """False when the stored token states a scope without the Jira search scope (a sign-in from before Jira was asked for)."""
    try:
        granted = json.loads(Path(token_file).read_text()).get("tokens", {}).get("scope")
    except (OSError, ValueError, AttributeError):
        return False
    return not isinstance(granted, str) or "search:jira:agent-interface" in granted.split()


async def _guarded(what: str, coro, empty):
    try:
        async with asyncio.timeout(LOOKUP_TIMEOUT):
            return await coro
    except Exception as exc:  # timeout, network, sign-in needed, bad reply: fail closed. The type only: never a token
        log.warning("access lookup: %s failed (%s); nothing from it", what, type(exc).__name__)
        return empty


async def lookup(atlassian_file: Path, code_file: Path, site: str) -> tuple[frozenset, frozenset, frozenset]:
    """(spaces, projects, repositories) one person can see, with only their own credentials."""
    from kb.shared_read import personal_sign_in

    async def atlassian():
        if not site or not personal_sign_in(atlassian_file):  # no sign-in: no call at all (and no file written)
            return frozenset(), frozenset()
        async with _atlassian(atlassian_file) as call:
            return await atlassian_keys(call, site)

    async def code():
        try:
            token = json.loads(code_file.read_text()).get("token")
        except (OSError, ValueError, AttributeError):
            token = None
        return await code_repos(token) if isinstance(token, str) and token else frozenset()
    (spaces, projects), repos = await asyncio.gather(_guarded("Atlassian", atlassian(), (frozenset(), frozenset())),
                                                     _guarded("code host", code(), frozenset()))
    return spaces, projects, repos


async def confirm(atlassian_file: Path, site: str, ids: list[str]) -> set[str] | None:
    """The ids one person's own Atlassian token can open (opened_items); None when the check could not run (failed, slow),
    an empty set when there is no sign-in (no call at all). Never starts a sign-in."""
    from kb.shared_read import personal_sign_in
    if not personal_sign_in(atlassian_file):
        return set()

    async def check():
        async with _atlassian(atlassian_file) as call:
            return await opened_items(call, site, ids, jira=_jira_search_granted(atlassian_file))
    return await _guarded("page check", check(), None)


def _strings(x, out: set) -> None:
    """Every string in a JSON-shaped answer (node ids among them)."""
    if isinstance(x, str):
        out.add(x)
    elif isinstance(x, dict):
        for v in x.values():
            _strings(v, out)
    elif isinstance(x, (list, tuple)):
        for v in x:
            _strings(v, out)


def register_map(app: FastAPI, handle, settings=None, token_file=None) -> None:
    """token_file(user) -> Path: the person's console token file (their code-host token sits beside it)."""
    from intelgraph import query
    from intelgraph.ui import STATIC, View
    from kb.settings_store import SettingsStore
    settings = settings or SettingsStore.from_env(Path(handle.path).parent / "settings")
    # (store, allow) -> view: a view is a function of the graph and the access list only, so people with the same list share it
    cached: OrderedDict = OrderedDict()
    # (user, site, token file) -> (until, lookup task): one person's own; never shared, dropped on sign-out
    people: dict[tuple, tuple[float, asyncio.Future]] = {}
    # user -> {page or issue node id: (until, can open)}: confirmed under the person's own token; never shared, dropped on sign-out.
    # ponytail: a person's expired entries are pruned only on their next request
    checked: dict[str, dict[str, tuple[float, bool]]] = {}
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

    def allow_for(store, pick: bool = False) -> tuple[str, ...] | None:
        """None locally; on a deployed app the access list under the current Settings (hidden if unreadable)."""
        return access_list(store, config()) if os.environ.get("DATABRICKS_APP_NAME") else None

    def request_rule(store, pick: bool = False) -> tuple[str, ...] | None:
        """The rule of the person this request is for (RULE). None set: nothing per person, the app-wide rule otherwise."""
        rule = RULE.get()
        if rule is None:
            return NOTHING if per_person() else allow_for(store, pick)
        return rule(store, pick)
    app.state.request_rule = request_rule

    async def graph_allow_for(user: str, atlassian_file: Path | None = None):
        """The per-person rule: an allow_for(store, pick=False) for this person. Locally without KB_PERSON_ACCESS=1 it is the
        app-wide one. atlassian_file: a token file held for this request (the signed API); default the console's.
        pick=True: the list for choosing which page ids to fetch live (nothing of them is shown unless the fetch returns
        them): the person's own spaces even where the admin keeps titles closed. user "": nothing."""
        if not per_person():
            return allow_for
        own = Path(token_file(user)) if user and token_file else None
        if own is None:
            return lambda store, pick=False: NOTHING
        atl = Path(atlassian_file) if atlassian_file else own
        site = str((config().get("atlassian") or {}).get("url") or "").rstrip("/").lower()
        key, now = (user, site, str(atl)), time.monotonic()
        hit = people.get(key)
        if not hit or hit[0] <= now:
            for k in [k for k, (until, _) in people.items() if until <= now]:
                del people[k]
            hit = people[key] = (now + PERSON_TTL, asyncio.ensure_future(lookup(atl, code_token_file(own), site)))
        spaces, projects, repos = await asyncio.shield(hit[1])  # one lookup per person at a time; a dropped request does not cancel it
        def rule(store, pick: bool = False) -> tuple[str, ...]:
            got = person_list(store, config(), spaces, projects, repos)
            return got + tuple(f"confluence:{k}" for k in sorted(spaces)) if pick else got
        admin = config()  # the live searches' cap (kb.confluence_connector): own spaces and projects the admin listed in Settings
        rule.live = (site, spaces & set((admin.get("confluence") or {}).get("spaces") or []),
                     projects & set((admin.get("jira") or {}).get("project_keys") or []))
        rule.confirm = lambda ids: confirmed(user, set(ids), atl)  # map titles offered to the retrieval loop's model (kb.agentic.explore)
        return rule
    app.state.graph_allow_for = graph_allow_for

    def forget_person(user: str) -> None:
        """Sign-out, sign-in or a token change: the next request looks this person up again."""
        for k in [k for k in people if k[0] == user]:
            del people[k]
        checked.pop(user, None)
    app.state.forget_person = forget_person

    async def confirmed(user: str, ids: set[str], own: Path | None = None) -> frozenset:
        """The page and issue ids this person's own Atlassian token can open, of those asked now or within PERSON_TTL. Never a
        sign-in, never another token; no sign-in, a failed or slow check = nothing new confirmed (and nothing cached).
        own: the person's token file held for this request (the signed API); default their console sign-in."""
        now, mine = time.monotonic(), checked.setdefault(user, {})
        for k in [k for k, (until, _) in mine.items() if until <= now]:
            del mine[k]
        ask = sorted(i for i in ids if i not in mine)[:CONFIRM_MAX]
        own = own or (Path(token_file(user)) if user and token_file else None)
        if ask and own:
            ok = await confirm(own, str((config().get("atlassian") or {}).get("url") or "").rstrip("/").lower(), ask)
            if ok is not None:
                for i in ask:
                    mine[i] = (now + PERSON_TTL, i in ok)
        return frozenset(i for i, (_, can) in mine.items() if can)

    def view(allow_fn, items: frozenset | None = None) -> View:
        """The view for this request's access list (and page/issue list), also installed for every query call the route makes."""
        try:
            store = handle.get()
        except FileNotFoundError:
            raise HTTPException(404, "no graph published yet")
        allow = allow_fn(store)
        query.ALLOW.set(allow)
        query.ITEMS.set(items)
        if (key := (store, allow, items)) not in cached:
            cached[key] = View(store)
            while len(cached) > VIEWS:
                cached.popitem(last=False)
        cached.move_to_end(key)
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
        user = identity(request)
        rule = await graph_allow_for(user)
        q = request.query_params
        repo = q.get("repo") or None
        if name not in ("graph", "repos", "search", "path", "node", "expand", "impact"):
            return JSONResponse({"detail": "not available on this map"}, status_code=404)

        def run(items: frozenset | None = None):
            v = view(rule, items)
            if name == "graph":
                return v.graph(repo)
            if name == "repos":
                return v.repos()
            if name == "search":
                return v.search(q.get("q", ""), repo)
            if name == "path":
                return {"path": v.path(q["a"], q["b"], repo)}
            out = getattr(v, name)(q["id"], repo)
            return {k: x for k, x in out.items() if k not in NODE_DROP} if name == "node" else out
        token, items_token = query.ALLOW.set(None), query.ITEMS.set(None)
        try:
            out = run()
            if per_person():  # every page and issue this answer shows: confirmed under the person's own token, or answered again without
                v, shown = view(rule), set()
                _strings(out, shown)
                ids = {i for i in shown if i.startswith(("conf:", "jira:")) and i in v.nodes}
                ok = await confirmed(user, ids)
                if ids - ok:
                    out = run(ok)
            return out
        except KeyError:
            raise HTTPException(404, "unknown node or missing parameter")
        finally:
            query.ALLOW.reset(token)
            query.ITEMS.reset(items_token)
