"""KB service: the shared KB layer as one HTTP service the prebuilt agents call (Databricks Apps).

A service, not an agent: it has no LLM of its own. The calling agent's LLM writes the answer; this
service fetches and checks the evidence (read) and verifies the answer (guard). One deployment
serves every worker agent; what each may do is still decided by the zero-trust policy per agent.

    agent --POST /api/read  {user, question, atlassian_token, ...}--> KB service --> Confluence (user's grant)
          <-- context: cleared sources S1..Sn or a refusal, + context_sig
              "agentic": true in the request = retry a thin-evidence refusal with other search words
              (kb.agentic; needs KB_LLM) and list each pass in "passes"; no model = one pass, said so
    agent --POST /api/guard {context, context_sig, answer}--> verified answer (unsupported sentences removed)

Who is calling: Databricks Apps authenticates every caller (OAuth) and forwards its identity in
X-Forwarded-Email / X-Forwarded-User. KB_AGENT_PRINCIPALS maps that identity (an agent's service
principal) to an agent name; anything unmapped is refused before any work. As a second factor every
request is HMAC-signed with KB_SIGNING_KEY (or, for an agent listed in KB_AGENT_KEYS, that agent's own key) (X-KB-Timestamp + X-KB-Signature over "<ts>.<body>");
a signed request is accepted once. A caller that
may send the same body twice in one second adds X-KB-Nonce (a fresh random value per attempt) and signs
"<ts>.<nonce>.<body>"; without the header nothing changes. The agent name then gets an internal SPIFFE
identity so the existing gateway policy applies unchanged.

Graph-first retrieval runs in-process: intelgraph's graph file (published by the build job) is read
here directly, so there is no app-to-app call. No graph file (yet) = keyword search alone, as before.
"""
from __future__ import annotations

import asyncio
import atexit
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from kb import agent_controls
from kb import request_kinds as rk
from kb.question import fields_problem, text_problem
from kb.settings_store import SettingsStore
from kb.web_map import forwarded, person

log = logging.getLogger("kb.service")
MAX_SKEW = 300  # seconds a signed request stays valid (replay window)
REFRESH = 300  # seconds between checks for a newer graph / vector file on the volume
NONCE = re.compile(r"[A-Za-z0-9_-]{8,64}")  # X-KB-Nonce, when a caller sends one


class Config:
    def __init__(self, env=os.environ):
        self.principals: dict[str, str] = {person(k): v for k, v in json.loads(env.get("KB_AGENT_PRINCIPALS", "{}")).items()}
        self.key = env.get("KB_SIGNING_KEY", "").encode()
        keys = json.loads(env.get("KB_AGENT_KEYS", "{}"))  # {agent name: its own signing key}
        if not isinstance(keys, dict) or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in keys.items()):
            raise RuntimeError("KB_AGENT_KEYS must be a JSON object of agent name to a non-empty key")
        self.agent_keys = {k: v.encode() for k, v in keys.items()}
        # The seal on /api/read's context: a key no agent signs with. Unset = the shared key (see HOW_TO_USE, part C).
        self.ctx_key = (env.get("KB_CONTEXT_KEY") or env.get("KB_SIGNING_KEY", "")).encode()
        self.ctx_max_age = int(env.get("KB_CONTEXT_MAX_AGE_SEC", "900"))
        self.rate_agent = int(env.get("KB_RATE_AGENT_PER_MIN", "120"))  # 0 = off
        self.rate_user = int(env.get("KB_RATE_USER_PER_MIN", "30"))  # 0 = off
        self.volume = env.get("KB_ASSET_VOLUME", "")
        self.audit_volume = env.get("KB_AUDIT_VOLUME", "")  # unset: the audit chain is copied to the asset volume
        self.data = Path(env.get("KB_DATA_DIR", "/tmp/kb-service"))
        self.app = env.get("DATABRICKS_APP_NAME", "kb-service")
        if not self.principals:
            raise RuntimeError("KB_AGENT_PRINCIPALS is required: which service principal is which agent")
        if set(self.agent_keys) - set(self.principals.values()):
            raise RuntimeError("KB_AGENT_KEYS names an agent that is not in KB_AGENT_PRINCIPALS")
        if any(not self.key_for(a) for a in self.principals.values()):
            raise RuntimeError("KB_SIGNING_KEY is required (a Databricks secret), or a KB_AGENT_KEYS entry for every agent: requests are HMAC-signed")
        if not self.ctx_key or self.ctx_key in self.agent_keys.values():
            raise RuntimeError("KB_CONTEXT_KEY (or KB_SIGNING_KEY) is required and must not be any agent's own key")

    def key_for(self, agent: str | None) -> bytes:
        """The key this agent signs with: its own when listed, never the shared one then."""
        if not agent:
            return b""
        return self.agent_keys[agent] if agent in self.agent_keys else self.key


def sign(key: bytes, ts: str, body: bytes, nonce: str = "") -> str:
    """The timestamp has 1-second resolution: a caller that may repeat a body within a second adds a nonce."""
    return hmac.new(key, ".".join(filter(None, (ts, nonce))).encode() + b"." + body, hashlib.sha256).hexdigest()


class GraphHandle:
    """intelgraph's graph file, reopened when the build job publishes a new one.

    One SQLite connection per thread: a connection shared by the event loop and the worker threads corrupted
    cursors under concurrent requests (InterfaceError, rows of one query read by another). A thread whose
    store is outdated drops it (closed when collected) and opens the new file; requests holding the old one finish on it."""

    def __init__(self, path: Path):
        self.path, self._local = path, threading.local()

    def get(self):
        from intelgraph.store import Store
        m = self.path.stat().st_mtime
        if getattr(self._local, "store", None) is None or m != self._local.mtime:
            self._local.store, self._local.mtime = Store(self.path), m
        return self._local.store


def _notary_key(raw: str):
    """KB_AUDIT_NOTARY_KEY: an Ed25519 private key, as PEM or as 64 hex characters (the raw 32 bytes). The value is never put in a message."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    try:
        key = load_pem_private_key(raw.encode(), None) if raw.startswith("-----") else Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))
    except ValueError:
        key = None
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("KB_AUDIT_NOTARY_KEY must be an Ed25519 private key (PEM or 64 hex characters)")
    return key


def _demo_pages(path: str):
    """File-backed stand-ins for Confluence (KB_DEMO_PAGES, the local sample demo only): page ids and a word-overlap search."""
    import re
    pages = [{"id": str(p["id"]), "title": p["title"], "url": "https://example.invalid/wiki" + p.get("_links", {}).get("webui", ""),
              "body": p["body"]["storage"]["value"]} for p in json.loads(Path(path).read_text())]
    words = lambda t: set(re.findall(r"[a-z0-9]{3,}", t.lower()))  # noqa: E731

    async def by_ids(ids: list[str], tok: Path) -> list[dict]:
        return [p for i in ids for p in pages if p["id"] == str(i)]

    async def search(q: str, n: int, tok: Path) -> dict:
        w = words(q)
        return {"pages": sorted(pages, key=lambda p: -len(w & words(p["title"] + " " + p["body"])))[:n]}
    return by_ids, search


def _demo_tickets(path: str | None):
    """File-backed stand-in for the live ticket text search (KB_DEMO_JIRA, a Jira export; the local sample demo only): every
    ticket is a candidate, as an OR-ed `text ~` search would return it, ranked the same way as live results. Unset: nothing."""
    from kb.intelgraph_fetch import ticket_seeds
    issues = [{"key": i["key"], "text": f"{i['fields'].get('summary') or ''}\n{i['fields'].get('description') or ''}"}
              for i in json.loads(Path(path).read_text())["issues"]] if path else []

    async def tickets(words: list[str], tok: Path) -> tuple[dict, str | None]:
        return ticket_seeds(issues, words), None
    return tickets


def _fetch(graph: Path, allow_for=lambda store, pick=False: None, store=None):
    """allow_for(store, pick=False): the asking person's rule, read per request (kb.web_map.RULE): every graph lookup, vector
    pick and live search below runs under it."""
    from kb import agentic, shared_read
    from kb.confluence_connector import fetch_by_ids, fetch_pages, search_tickets
    from kb import intelgraph_fetch
    from kb.intelgraph_fetch import graph_first, local_graph, local_grep, ticket_seeds

    async def search(q: str, n: int, tok: Path) -> dict:
        return await fetch_pages(q, max_pages=n, token_file=tok)

    async def tickets(words: list[str], tok: Path) -> tuple[dict, str | None]:  # live, under the person's own token file
        found, note = await search_tickets(words, tok)
        return ticket_seeds(found, words), note
    if os.environ.get("KB_DEMO_PAGES"):  # off unless set; the console shows a banner while it is on
        if os.environ.get("DATABRICKS_APP_NAME"):  # fixture pages would answer the signed agent API too
            raise RuntimeError("KB_DEMO_PAGES is for the local demo only: unset it in a deployed app")
        fetch_by_ids, search = _demo_pages(os.environ["KB_DEMO_PAGES"])
        tickets = _demo_tickets(os.environ.get("KB_DEMO_JIRA"))
    handle = GraphHandle(graph)
    # Pages by meaning, from the body vectors the graph build writes: always on, for the demo too. No vectors: [] and the
    # pick is graph + search as before. The search keeps its own slots in graph_first (SEARCH_SLOTS).
    nearest = {"nearest": intelgraph_fetch.local_nearest(handle, allow_for)}

    loc, code_source = local_graph(handle, allow_for)  # page ids under the person's pick list; code, commits and tickets under their rule
    # Live only, nothing stored: model-written searches (with KB_LLM), a ticket text search and a code search at question time.
    nearest |= {"rewrite": agentic.searches(), "code_search": local_grep(handle, allow_for)}
    first = graph_first(loc, fetch_by_ids, search, code_source, tickets=tickets, **nearest)

    async def fetch(q: str, n: int, tok: Path) -> dict:
        # Chosen per request: the refresher can publish the first graph long after the app started.
        if store is not None and shared_read.enabled() and not shared_read.personal_sign_in(tok):
            # KB_SHARED_READ (dev only): no personal sign-in, so the stored key reads. Any failure falls through
            # to today's path, which ends as sign-in required. Only the exception type is logged.
            try:
                if reader := await asyncio.to_thread(shared_read.Reader.from_store, store):
                    via = graph_first(loc, reader.by_ids, reader.search, code_source, **nearest) if graph.exists() else reader.search
                    return {**await via(q, n, tok), "shared_read": True}
            except Exception as exc:
                log.warning("shared read failed, asking for sign-in instead: %s", type(exc).__name__)
        return await (first if graph.exists() else search)(q, n, tok)
    return fetch


@lru_cache(maxsize=4)
def _stores_content(path: str, mtime: float) -> bool:
    from intelgraph.store import Store
    s = Store(path)
    try:
        return s.stores_content()
    finally:
        s.close()


def _meaning(graph: Path) -> dict:
    """Is search by meaning really on for the graph: title and name vectors stored, of the model this app runs, and that model
    loadable here? False: pages are picked by their words only; the reason says what to fix. Also: does the graph store
    content (bodies)? The rule is map only; a deployed app refuses such a graph when it pulls it (_pull_graph) and reports, loudly,
    one that reached its disk another way (the fix is a rebuild)."""
    if not graph.exists():
        return {"graph_meaning": False, "graph_vectors": 0, "graph_meaning_problem": "no graph", "graph_stores_content": False}
    from intelgraph import embed
    g = GraphHandle(graph).get()
    rows = g.db.execute("SELECT count(*) FROM vectors").fetchone()[0]
    content = _stores_content(str(graph), graph.stat().st_mtime)
    loud = {"graph_content_problem": "this graph stores page, ticket or code content; only the map may be stored. Rebuild it "
                                     "(the kb-refresh job strips it) and remove the old copies under <volume>/history/ (docs/RUNBOOK.md)"} \
        if content and os.environ.get("DATABRICKS_APP_NAME") else {}
    problem = ("the graph has no meaning vectors (build it with INTELGRAPH_EMBED=local and the model in KB_MODEL_CACHE)" if not rows else
               f"the graph's vectors are of {g.get_meta('vec_model')!r}, this app runs {embed.MODEL!r}" if g.get_meta("vec_model") != embed.MODEL else
               f"the model {embed.MODEL} is not loadable here (KB_EMBEDDING_BACKEND=local and the model in KB_MODEL_CACHE)"
               if not embed.meaning_embedder() else "")
    return {"graph_meaning": not problem, "graph_vectors": rows, **({"graph_meaning_problem": problem} if problem else {}),
            "graph_stores_content": content, **loud}


def _sync_assets(cfg: Config) -> dict:
    """Models, vectors and graph from the volume to local disk (local disk is lost on restart)."""
    from kb import assets
    got = {"models": 0, "vectors": False, "graph": False}
    if cfg.volume:
        got["models"] = assets.pull_dir(cfg.volume, "models", cfg.data / "models")
        if not os.environ.get("DATABRICKS_APP_NAME"):  # page-body vectors: never onto a deployed app's disk
            got["vectors"] = assets.pull(cfg.volume, "vectors.db", cfg.data / "vectors.db")
        got["graph"] = _pull_graph(cfg)
    return got


REFUSED: dict[str, str] = {}  # {"graph_refused": why} while a deployed app refuses the published graph; shown by /api/health


def _pull_graph(cfg: Config) -> bool:
    """The published graph onto local disk. A deployed app takes only a map-only graph (Rule 1): one that stores content is
    removed from this disk before it is ever opened for a request (the volume is untouched), the app keeps what it had (none:
    "no graph published yet") and health says why."""
    from kb import assets, ops_checks
    new = cfg.data / "graph.pull.db"
    if not assets.pull(cfg.volume, "graph.db", new):
        return False
    if os.environ.get("DATABRICKS_APP_NAME") and ops_checks.stores_content(new):
        new.unlink()
        REFUSED["graph_refused"] = ("the published graph stores page, ticket or code content; only the map may be stored, so this "
                                    "app does not load it. Rebuild it (the kb-refresh job strips it); docs/RUNBOOK.md")
        log.error("published graph refused: it stores content (Rule 1)")
        return False
    REFUSED.pop("graph_refused", None)
    os.replace(new, cfg.data / "graph.db")
    return True


def create_app(cfg: Config | None = None, fetch=None) -> FastAPI:
    cfg = cfg or Config()
    cfg.data.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("KB_MODEL_CACHE", str(cfg.data / "models"))
    if os.environ.get("DATABRICKS_APP_NAME"):  # passage vectors are derived from page text: memory only on a deployed app
        os.environ.pop("KB_VECTOR_DB", None)
    else:
        os.environ.setdefault("KB_VECTOR_DB", str(cfg.data / "vectors.db"))
    synced = _sync_assets(cfg) if fetch is None else {}

    from kb import agentic, generation, shared_read, web_map
    from kb.agent_kb_layer import AgentKBLayer, KBContext, Source
    from kb.audit_log import HashChainLogger
    from kb.confluence_connector import SignInRequired
    from kb.malware_scan import _clamscan_path
    from kb.zerotrust.gateway import AccessDenied, KBGateway
    from kb.zerotrust.spiffe_id import parse_spiffe_id
    from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid

    domain = "kb.internal"
    ca, ca_key = generate_trust_bundle(domain)  # internal only: maps a verified caller to the policy's identity
    # One file (= one hash chain) per app start: the volume copy of an earlier start is never overwritten.
    audit_path = cfg.data / f"audit-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.jsonl"
    if os.environ.get("LAKEBASE_HOST"):  # durable: the hash chain lives in Lakebase, safe with several replicas
        from kb.databricks.lakebase_audit_log import LakebaseAuditLog
        from kb.databricks.lakebase_connection import build_connection_pool
        audit, audit_path = LakebaseAuditLog(build_connection_pool()), None
        audit_signed = False  # ponytail: the Lakebase chain has no notary signature
    else:  # local chain, copied to the volume by the refresher (local disk is lost on restart)
        notary = os.environ.get("KB_AUDIT_NOTARY_KEY", "").strip()  # optional; unset = an unsigned chain, as before
        audit, audit_signed = HashChainLogger(audit_path, notary_key=_notary_key(notary) if notary else None), bool(notary)
    store = SettingsStore.from_env(cfg.data / "settings")
    if shared_read.enabled() and web_map.per_person():  # one stored key reading for everyone cannot be one person's own access
        raise RuntimeError("KB_SHARED_READ cannot be on with per-person access (always on in a deployed app): unset it")
    # app: defined below; the rule is the asking person's, read per request
    fetch = fetch or _fetch(cfg.data / "graph.db", lambda store, pick=False: app.state.request_rule(store, pick), store)

    def names(terms):  # None while there is no graph: the layer then keeps the subject as the rules read it
        if not (cfg.data / "graph.db").exists():
            return None
        g = graph.get()
        return rk.names(g, app.state.request_rule(g), terms)  # the asking person's rule: which names exist is theirs to learn
    layer = AgentKBLayer(KBGateway([ca], audit), audit, cfg.data / "tokens", fetch=fetch, names=names)
    certs: dict[str, object] = {}
    # Signed requests already accepted: (timestamp, signature) -> when the pair stops being valid.
    # Kept in the data dir, so a restart that keeps the disk does not forget. ponytail: one process on one disk (one replica,
    # one worker); move to shared storage (Lakebase) if the app scales out. Rate counters stay in memory.
    seen_db = sqlite3.connect(cfg.data / "seen.db", check_same_thread=False)
    seen_db.execute("CREATE TABLE IF NOT EXISTS seen (ts TEXT, sig TEXT, until REAL, PRIMARY KEY (ts, sig))")
    limiter = agent_controls.RateLimiter()
    disabled = agent_controls.Disabled(store)  # the Settings page switches agents off; read with a short cache
    holding: dict[Path, int] = {}  # token file -> requests in flight that remove it when the last one ends
    app = FastAPI(title="KB service", version="1.0")
    # For the console banner and /api/health: would the stored key read for this user now?
    app.state.shared_read = lambda tok=None: shared_read.Reader.from_store(store) is not None and not (tok and shared_read.personal_sign_in(tok))

    @app.middleware("http")
    async def safe_headers(request: Request, call_next):
        # The console and Settings send their own X-KB-Console header: a page framed by another site could
        # make an admin click Build or Disconnect. No page of this service may be framed.
        r = await call_next(request)
        r.headers.setdefault("X-Content-Type-Options", "nosniff")
        r.headers.setdefault("X-Frame-Options", "DENY")
        r.headers.setdefault("Referrer-Policy", "no-referrer")
        if "content-security-policy" not in r.headers:  # /map sets its own full policy
            r.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return r

    def refuse(code: int, message: str, request: Request, event: str, name: str, reason: str, headers=None, **extra):
        audit.append({"event": event, "decision": "deny", "agent": name, "path": request.url.path, "reason": reason, **extra})
        raise HTTPException(code, message, headers=headers)

    def limited(request: Request, name: str, scope: str, key: tuple, limit: int, **extra) -> None:
        wait = limiter.check(key, limit)
        if wait:
            refuse(429, "too many requests, retry later", request, "kb_service_rate_limit", name,
                   f"{scope} limit of {limit} per minute", headers={"Retry-After": str(wait)}, scope=scope, **extra)

    def agent_of(request: Request, body: bytes) -> str:
        who = forwarded(request)  # the proxy's headers (see web_map.forwarded for the trust assumption)
        name = cfg.principals.get(who)
        ts, sig = request.headers.get("x-kb-timestamp", ""), request.headers.get("x-kb-signature", "")
        nonce = request.headers.get("x-kb-nonce", "")  # optional; part of the signature, so each attempt is distinct
        fresh = ts.isdigit() and abs(time.time() - int(ts)) <= MAX_SKEW and (not nonce or NONCE.fullmatch(nonce))
        reason = ("unknown caller" if not name else
                  "bad or stale signature" if not fresh or not hmac.compare_digest(sign(cfg.key_for(name), ts, body, nonce).encode(), sig.encode()) else
                  "replayed request" if seen_db.execute("SELECT 1 FROM seen WHERE ts = ? AND sig = ?", (ts, sig)).fetchone() else None)
        if reason:
            audit.append({"event": "kb_service_call", "decision": "deny", "path": request.url.path,
                          "caller": hashlib.sha256(who.encode()).hexdigest()[:16], "reason": reason,
                          **({"agent": name} if name else {})})
            raise HTTPException(403, "caller not recognised or request not signed")
        seen_db.execute("DELETE FROM seen WHERE until < ?", (time.time(),))  # pruned by age: bounded by one window of traffic
        seen_db.execute("INSERT OR REPLACE INTO seen VALUES (?, ?, ?)", (ts, sig, int(ts) + MAX_SKEW))
        seen_db.commit()
        if name in disabled.names():  # same message as an unknown caller: the caller learns nothing
            refuse(403, "caller not recognised or request not signed", request, "kb_service_call", name, "agent disabled by an admin")
        limited(request, name, "agent", ("agent", name), cfg.rate_agent)
        return name

    def cert(name: str):
        # Short-lived by design: re-issue before expiry, or every request fails once the first one lapses.
        c = certs.get(name)
        if c is None or c.not_valid_after_utc.timestamp() - time.time() < 60:
            c = certs[name] = issue_leaf_svid(parse_spiffe_id(f"spiffe://{domain}/agent/{name}"), ca, ca_key)[0]
        return c

    def hold_token(user: str, token: dict | None) -> Path | None:
        """The user's token file for this request, or None when the file is not this service's to remove."""
        path = layer._token_file(user)
        if token:
            # The calling agent passes the user's own Atlassian token; Confluence enforces that user's access.
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(json.dumps({"tokens": token}))
            path.chmod(0o600)
        elif path.exists() and path not in holding:
            return None  # a local sign-in's file: left alone
        # No token and no file: the OAuth client still saves its client registration at this path before
        # it finds there is nobody to sign in, so the path is removed after this request as well.
        holding[path] = holding.get(path, 0) + 1
        return path

    def drop_token(path: Path | None) -> None:
        """Nothing about the user stays on disk after the request: removed once no other request for the
        same user is still using the file."""
        if path is None:
            return
        holding[path] -= 1
        if not holding[path]:
            del holding[path]
            path.unlink(missing_ok=True)

    def clean_related(extras: dict, agent: str) -> dict:
        """Commit subjects, ticket titles and code labels reach the agent beside the context: they get the page scan too
        (one scan for the lot; item by item only when it fails). What fails is dropped and audited, never shown."""
        from kb.security_validation import Verdict

        def ok(items: list) -> bool:
            verdict, _, _, masked = layer._scan_now({"id": "related", "title": "related", "body": json.dumps(items)})
            return verdict == Verdict.CLEARED and not masked
        rel = extras["related"]
        for k in ("code", "changes", "issues"):
            if rel.get(k) and not ok(rel[k]):
                keep = [i for i in rel[k] if ok([i])]
                audit.append({"event": "kb_service_related", "decision": "deny", "agent": agent, "list": k, "dropped": len(rel[k]) - len(keep),
                              "reason": "graph text failed the page scan"})
                extras = {**extras, "related": {**extras["related"], k: keep}}
                rel = extras["related"]
        return extras

    def context_sig(ctx: dict) -> str:
        return hmac.new(cfg.ctx_key, json.dumps(ctx, sort_keys=True).encode(), hashlib.sha256).hexdigest()

    @app.get("/api/health")
    def health():
        graph = cfg.data / "graph.db"
        try:  # the build stores {"<source>": "<short error>"} for each source that did not sync; absent or unreadable = none
            failed = sorted(json.loads(GraphHandle(graph).get().get_meta("source_errors") or "{}")) if graph.exists() else []
        except (ValueError, TypeError):
            failed = []
        return {"status": "ok", "malware_scanner": "clamav" if _clamscan_path() else "heuristic (ClamAV unavailable)",
                "embedding": os.environ.get("KB_EMBEDDING_BACKEND", "hash"), "graph": graph.exists(),
                **_meaning(graph), "vectors": Path(os.environ.get("KB_VECTOR_DB") or "/nonexistent").exists(), "agents": len(set(cfg.principals.values())),
                "agentic": bool(os.environ.get("KB_LLM")), "reranker": os.environ.get("KB_RERANKER") or "local",
                "assets_synced": synced, "shared_read": app.state.shared_read(),
                "graph_sources_failed": len(failed), "audit_signed": audit_signed, **REFUSED}  # names: admins, on the Settings page

    @app.post("/api/read")
    async def read(request: Request):
        body = await request.body()
        name = agent_of(request, body)
        import base64
        try:  # a signed but malformed body is the caller's mistake: 400, not a 500
            req = json.loads(body)
            if not isinstance(req["user"], str) or not req["user"] or fields_problem(req) or text_problem(req["user"]):
                raise ValueError
            if not isinstance(req.get("files", []), list) or not all(isinstance(f["name"], str) and isinstance(f["data_b64"], str) for f in req.get("files", [])):
                raise ValueError
            files = [(f["name"], base64.b64decode(f["data_b64"])) for f in req.get("files", [])]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, "send {user, question} as JSON (files: [{name, data_b64}])")
        req["user"] = person(req["user"])  # one spelling for the token file, the owner check, the rule cache and the audit hash
        user_hash = hashlib.sha256(req["user"].encode()).hexdigest()[:16]
        limited(request, name, "user", ("user", name, user_hash), cfg.rate_user, user_hash=user_hash)
        if req.get("atlassian_token") and req["user"] not in await shared_read.token_owner(req["atlassian_token"]):
            # The agent names the user; only the token's own owner may be read for. Unknown owner = refuse.
            refuse(403, "that Atlassian token does not belong to this user", request, "kb_service_call", name, "token owner is not the claimed user", user_hash=user_hash)
        if not req.get("atlassian_token") and web_map.per_person():
            # A bare user name is no credential: reading would use whatever token file another request for that name holds now.
            return JSONResponse({"error": "sign_in_required", "detail": "send the user's own atlassian_token"}, status_code=401)
        token = hold_token(req["user"], req.get("atlassian_token"))
        extra: dict = {}  # only when the request asked for agentic search: the default response is unchanged
        try:
            # The map under this person's own rule, looked up now, while the token file exists. Only a user the token-owner
            # check verified (above) gets one; a bare user name (open mode only) gets the app-wide rule, never a person's.
            rule = await app.state.graph_allow_for(req["user"] if req.get("atlassian_token") else "", atlassian_file=token)
        except BaseException:
            drop_token(token)
            raise
        marker = web_map.RULE.set(rule)
        try:
            if req.get("agentic") and os.environ.get("KB_LLM"):
                def chat(system: str, user: str, max_tokens: int = 400) -> str:
                    try:
                        return generation.chat(system, user, max_tokens)
                    except Exception as exc:  # the first read is already done: a model outage must not fail it
                        log.warning("agentic rewrite failed (%s): returning the first read", type(exc).__name__)
                        extra["agentic"] = "unavailable: model call failed"
                        return ""  # no new query: the loop stops
                ctx, passes = await agentic.read(layer, cert(name), req["user"], req["question"],
                                                 previous=req.get("previous"), files=files, chat=chat)
                extra = {"agentic": True, **extra, "passes": passes}
            else:
                ctx = await layer.read(cert(name), req["user"], req["question"], previous=req.get("previous"), files=files)
                if req.get("agentic"):
                    extra = {"agentic": "unavailable: no model configured",
                             "passes": [{"query": req["question"], "status": ctx.status, "reason": ctx.refusal_reason}]}
        except AccessDenied as exc:
            raise HTTPException(403, str(exc))
        except (SignInRequired, ExceptionGroup) as exc:
            # A missing/expired user token; the MCP client's task group may wrap it. ExceptionGroup, not
            # BaseExceptionGroup: a group carrying CancelledError or KeyboardInterrupt is never caught here.
            if isinstance(exc, ExceptionGroup) and exc.subgroup(SignInRequired) is None:
                raise
            log.warning("read by %s refused: Atlassian sign-in required for the user", name)
            return JSONResponse({"error": "sign_in_required"}, status_code=401)
        finally:
            web_map.RULE.reset(marker)
            drop_token(token)
        out = {**{k: v for k, v in asdict(ctx).items() if k != "live"}, "issued_to": name, "issued_at": int(agent_controls.now())}  # the seal covers both
        if (cfg.data / "graph.db").exists():  # beside the seal, never in it: an agent that ignores these behaves as before
            try:
                def lists():  # a worker thread's own connection
                    store = graph.get()
                    return clean_related(rk.api_extras(store, rule(store), ctx), name)
                extra |= await asyncio.to_thread(lists)
            except Exception as exc:  # the lists are a courtesy: the read itself stands
                log.warning("related lists unavailable: %s", type(exc).__name__)
        return {"context": out, "context_sig": context_sig(out), **extra}

    @app.post("/api/guard")
    async def guard(request: Request):
        body = await request.body()
        name = agent_of(request, body)
        try:
            req = json.loads(body)
            context, answer = req["context"], req["answer"]
            if not isinstance(context, dict) or not isinstance(answer, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise HTTPException(400, "send {context, context_sig, answer} as JSON")
        # The context must be the one /api/read returned: an edited source list could make anything look supported.
        if not hmac.compare_digest(context_sig(context).encode(), str(req.get("context_sig", "")).encode()):
            raise HTTPException(400, "context was altered or not issued by this service")
        c = dict(context)
        issued_to, issued_at = c.pop("issued_to", None), c.pop("issued_at", None)
        if not isinstance(issued_to, str) or not isinstance(issued_at, int):
            raise HTTPException(400, "context was altered or not issued by this service")
        if not hmac.compare_digest(issued_to.encode(), name.encode()):
            refuse(403, "this context was not issued to the calling agent", request, "kb_service_context", name, "context issued to another agent")
        if cfg.ctx_max_age > 0 and agent_controls.now() - issued_at > cfg.ctx_max_age:
            refuse(400, "this context is too old; read again", request, "kb_service_context", name, "context expired")
        c["sources"] = [Source(**s) for s in c["sources"]]
        try:
            result = layer.guard(cert(name), answer, KBContext(**c))
        except Exception as exc:  # the guard's judge is a model call: an outage is a clear 503, never a bare 500
            log.warning("guard by %s failed: %s", name, type(exc).__name__)  # type only: never the message
            raise HTTPException(503, "the model that checks answers did not respond; the answer was not checked, retry later")
        return {"status": result.status, "answer": result.answer, "refusal_reason": result.refusal_reason,
                "removed": [cl.text for cl in result.claims if not cl.supported]}

    # Browser screens: a read-only graph map and a question console (their own token dir, never read above).
    from kb.web_console import register_console
    from kb.web_map import register_map
    from kb.web_settings import register_settings
    graph = GraphHandle(cfg.data / "graph.db")
    console_layer = AgentKBLayer(KBGateway([ca], audit), audit, cfg.data / "console-tokens", fetch=fetch, names=names)
    register_map(app, graph, token_file=console_layer._token_file)  # per-person map access: the console's own token files
    register_console(app, cfg, console_layer, audit, lambda: cert("intake-agent"), graph)
    register_settings(app, cfg, audit, store=store, agents=disabled)
    if cfg.volume:
        _start_refresher(cfg, audit_path)
    return app


def _start_refresher(cfg: Config, audit_path: Path | None) -> None:
    """Every REFRESH seconds: pull a newer graph/vector file, push the audit chain to the volume."""
    from kb import assets
    names = ("graph.db",) if os.environ.get("DATABRICKS_APP_NAME") else ("graph.db", "vectors.db")  # no body vectors on a deployed app
    seen = {n: assets.modified(f"{cfg.volume}/{n}") for n in names}

    def loop():
        while True:
            time.sleep(REFRESH)
            try:
                _refresh_once(cfg, audit_path, seen)
            except Exception:  # a failed refresh keeps the current files; logged, retried next round
                log.exception("asset refresh failed")
    threading.Thread(target=loop, daemon=True, name="kb-assets").start()
    atexit.register(_push_audit, cfg, audit_path)  # a clean stop uploads the last events too; a kill still loses up to REFRESH seconds


def _refresh_once(cfg: Config, audit_path: Path | None, seen: dict) -> None:
    from kb import assets
    for n in seen:
        m = assets.modified(f"{cfg.volume}/{n}")
        if m and m != seen[n] and (_pull_graph(cfg) if n == "graph.db" else assets.pull(cfg.volume, n, cfg.data / n)):
            seen[n] = m
            if n == "vectors.db":
                from kb import local_models
                local_models._vector_db.cache_clear()  # next lookup opens the new file
    _push_audit(cfg, audit_path)


def _push_audit(cfg: Config, audit_path: Path | None) -> None:
    from kb import assets
    if audit_path is not None and audit_path.exists():
        # Its own volume when configured, so the app needs no write access to the models, graph and vectors.
        assets.push(audit_path, cfg.audit_volume or cfg.volume, f"audit/{cfg.app}-{audit_path.name}")
