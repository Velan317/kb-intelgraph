"""/ and /console: a browser page to ask the KB a question, run as the intake-agent identity.

The same AgentKBLayer as the API, but the caller is a person, so these routes are not HMAC-signed (a
browser cannot sign): they need the Databricks login the Apps proxy forwards, plus a custom header that
makes cross-site posts impossible. Each person's Confluence grant is their own: a token file per
identity under <data>/console-tokens (never read by the signed /api/read), obtained by an OAuth
sign-in that cannot open a browser here, so the authorization URL goes back to the page and Atlassian
redirects to /console/callback on this app. A person may also save their own code-host personal access token
(beside their Confluence token file, same folder and mode): it decides which repositories they see. It is never
logged or sent back, and can be removed. On save the code host is asked whose token it is; that login is kept beside the
token, shown to the person and audited (the code host gives no email to match, so it is recorded, not enforced). An
Atlassian sign-in must belong to the signed-in person: its owner's email must equal the forwarded email, or it is deleted.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from mcp.shared.auth import AuthorizationCodeResult

from kb import agentic, conversation, generation, obs, products, request_kinds as rk, trace
from kb.confluence_connector import SIGN_IN, narrow_scope
from kb.question import fields_problem, on_subject
from kb.settings_store import clean_token
from kb.shared_read import token_owner
from kb.web_map import RULE, code_login, code_token_file, identity

log = logging.getLogger("kb.console")
TTL = 600  # seconds a started sign-in stays valid
OPEN_ANSWERS = 1000  # answers that can still receive feedback (the oldest are forgotten first)
ANSWER_ID = re.compile(r"[0-9a-f]{16}")
PROGRESS_ID = re.compile(r"[0-9a-f]{16,32}")  # the page's own random id for polling one request's progress
COMMENT_MAX = 500
FEEDBACK_BODY_MAX = 4096  # bytes: a verdict, an id and 500 characters never need more
ASK_BODY_MAX = 65536  # bytes: a 2,000-character question and its flags never need more
PAGE = Path(__file__).with_name("console.html")
DONE = ('<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">'
        '<title>Confluence sign-in</title><body style="font:16px system-ui;max-width:32em;margin:15vh auto;padding:0 1em">'
        '<h2>{msg}</h2><p><a href="/">Return to the console</a></p>')


@dataclass
class Pending:
    user: str
    fut: asyncio.Future
    until: float


def register_console(app: FastAPI, cfg, layer, audit, cert, handle) -> None:
    tokens = cfg.data / "console-tokens"
    tokens.mkdir(mode=0o700, parents=True, exist_ok=True)
    tokens.chmod(0o700)
    pending: dict[str, Pending] = {}  # state -> sign-in; ponytail: in this process only, as the replay cache is
    # answer id -> {user hash, source titles shown, done}; ponytail: this process only (a restart closes feedback
    # on answers already shown), and the oldest are dropped past OPEN_ANSWERS; Lakebase if feedback must outlive a restart
    answers: OrderedDict[str, dict] = OrderedDict()
    running: set[asyncio.Task] = set()  # reads that wait for a sign-in: kept so they are not collected mid-wait
    talks = conversation.Conversations()  # per person, in memory only (kb.conversation)
    under_way: dict[tuple[str, str], dict] = {}  # (caller, progress id) -> the request's trace while it runs: stage names and counts only

    def posted(request: Request) -> str:
        if request.headers.get("x-kb-console") != "1":  # forces a CORS preflight this app never answers
            raise HTTPException(403, "forbidden")
        return identity(request)

    def redirect_uri(request: Request) -> str:
        base = os.environ.get("DATABRICKS_APP_URL", "").rstrip("/")
        if not base:
            host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
            local = host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost")  # plain http is only for the local demo
            base = f"{request.url.scheme if local else 'https'}://{host}"
        return base + "/console/callback"

    def hooks(user: str, uri: str, url_fut: asyncio.Future) -> dict:
        box: dict = {}

        async def redirect(url: str) -> None:  # instead of opening a browser: hand the URL to the page
            state = parse_qs(urlparse(url).query)["state"][0]
            now = time.time()
            for k in [k for k, p in pending.items() if p.until < now]:
                pending.pop(k).fut.cancel()
            pending[state] = Pending(user, asyncio.get_running_loop().create_future(), now + TTL)
            box["state"] = state
            if not url_fut.done():
                url_fut.set_result(narrow_scope(url))

        async def callback() -> AuthorizationCodeResult:
            try:
                return await asyncio.wait_for(pending[box["state"]].fut, TTL)
            finally:
                pending.pop(box["state"], None)
        return {"redirect_handler": redirect, "callback_handler": callback, "redirect_uri": uri}

    def drop_stale_registration(path: Path, uri: str) -> None:
        """A client registered for another redirect address cannot complete this sign-in."""
        try:
            client = json.loads(path.read_text()).get("client") or {}
        except (OSError, ValueError):
            return
        if client and uri not in client.get("redirect_uris", []):
            path.unlink(missing_ok=True)

    def signed_in(path: Path) -> bool:
        try:
            return bool(json.loads(path.read_text()).get("tokens"))
        except (OSError, ValueError):
            return False

    def forget(who: str) -> None:  # the person's cached access list (kb.web_map), looked up again on the next request
        if f := getattr(app.state, "forget_person", None):
            f(who)

    def saved_login(who: str) -> str | None:
        try:
            return json.loads(code_token_file(layer._token_file(who)).read_text()).get("login")
        except (OSError, ValueError, AttributeError):
            return None

    def ended(task: asyncio.Task) -> None:
        running.discard(task)
        if not task.cancelled() and task.exception():
            log.info("read behind a sign-in ended: %s", type(task.exception()).__name__)  # type only: never the message

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():  # no icon: an empty answer keeps every page's browser console clean
        return Response(status_code=204)

    @app.get("/")
    @app.get("/console")
    def page():
        return FileResponse(PAGE, headers={"Cache-Control": "no-store"})

    @app.get("/console/api/state")
    def state(request: Request):
        who = identity(request)
        demo = os.environ.get("KB_DEMO_PAGES", "")
        try:  # the answer key sits next to the sample pages
            items = json.loads(Path(demo).with_name("questions.json").read_text())["items"] if demo else []
        except (OSError, ValueError, KeyError):
            items = []
        return {"graph": (cfg.data / "graph.db").exists(), "model": os.environ.get("KB_LLM", "").split(":", 1)[-1] or None,
                "demo": bool(demo), "shared_read": app.state.shared_read(layer._token_file(who)), "signed_in": signed_in(layer._token_file(who)),
                "code_token": code_token_file(layer._token_file(who)).exists(), "code_login": saved_login(who),
                "examples": [i["question"] for i in items if i.get("kind") == "answerable"][:4]}

    @app.post("/console/api/ask")
    async def ask(request: Request):
        who = posted(request)
        from kb.service import capped_body
        raw = await capped_body(request, ASK_BODY_MAX)
        try:
            req = json.loads(raw)
            assert isinstance(req, dict)
        except (ValueError, AssertionError):
            raise HTTPException(400, "send {question, agentic}")
        if problem := fields_problem(req, 2000, words=True):
            raise HTTPException(400, problem)
        if not isinstance(req.get("new", False), bool) or not (req.get("progress") is None or PROGRESS_ID.fullmatch(str(req["progress"]))):
            raise HTTPException(400, "new must be true or false, progress a 16-32 character hex id")
        question, previous, agentic_on = req["question"].strip(), req.get("previous"), req.get("agentic", False)
        caller = hashlib.sha256(who.encode()).hexdigest()[:16]
        if req.get("new"):
            talks.clear(caller)
        if said := conversation.small_talk(question):  # a greeting or "what can you do": no read, no model call
            return quick(caller, "chat", {"kind": "chat", "text": said, "sources": []})
        key = (caller, req["progress"]) if req.get("progress") else None
        if key:
            under_way[key] = trace.current()
        try:
            return await answer(request, who, caller, question, previous, agentic_on)
        finally:
            under_way.pop(key, None)

    def quick(caller: str, outcome: str, reply: dict, clarify: dict | None = None) -> dict:
        """A reply given without any read (small talk, or our question asked again): the full response shape, nothing read."""
        obs.note(caller=caller, outcome="question_back" if clarify else outcome)
        return {"kind": "vague" if clarify else "chat", "outcome": outcome, "reply": reply, "final": None, "clarify": clarify,
                "retrieval": {"status": "refused", "refusal": None, "sources": []}, "related": {}, "graph_pages": [], "withheld": [],
                "answer_id": None, "ms": {"retrieve": 0, "answer": 0}, "tokens": {"in": 0, "out": 0, "calls": 0}, "draft": "", "note": None,
                "conversation": {"turn": len(talks.turns(caller)), "followup": False, "resolved": False},
                "request_id": trace.current()["id"], "trace": obs.summary()}

    @app.get("/console/api/progress/{pid}")
    def progress(pid: str, request: Request):
        """The stage a running request of this person is in, and how many pages it has read: names and numbers only."""
        who = identity(request)
        t = under_way.get((hashlib.sha256(who.encode()).hexdigest()[:16], pid)) if PROGRESS_ID.fullmatch(pid) else None
        return {"stage": t.get("now"), "pages_read": t["counts"].get("pages_read", 0)} if t else {"stage": None}

    async def answer(request: Request, who: str, caller: str, question: str, previous: str | None, agentic_on: bool) -> dict:
        from kb.zerotrust.gateway import AccessDenied
        answer_id = secrets.token_hex(8)
        obs.note(caller=caller)
        audit.append({"event": "kb_console_ask", "decision": "allow", "caller": caller, "chars": len(question), "answer": answer_id})
        uri, c = redirect_uri(request), cert()
        drop_stale_registration(layer._token_file(who), uri)
        before, t0 = dict(generation.USAGE), time.perf_counter()
        url_fut = asyncio.get_running_loop().create_future()
        with trace.stage("access"):
            rule = await app.state.graph_allow_for(who)  # this person's own rule, for the read below and the lists after it
        turns = talks.turns(caller) if previous is None else []  # an explicit "previous" (API callers) replaces the conversation
        spaces = await asyncio.to_thread(lambda: rk.spaces(handle.get(), rule(handle.get()))) if turns and (cfg.data / "graph.db").exists() else []

        def other(q: str, carried: list[str]) -> bool:  # the request names a product (space) the conversation was not about
            return any(products.names_space(q, k, label) and not {k, label} & set(carried) for k, label in spaces)
        said = conversation.resolve(question, turns, other)
        if again := said.get("ask_again"):  # the reply fits more than one choice: ask again with just those, nothing read
            talks.add(caller, {**turns[-1], "clarify": again})
            return quick(caller, "needs_clarification", {"kind": "question", "text": again["question"], "sources": []}, again)
        if previous is not None:
            said["previous"] = previous
        question, previous = said["question"], said["previous"]

        async def read():
            with trace.stage("read"):
                if agentic_on and os.environ.get("KB_LLM"):
                    return await agentic.read(layer, c, who, question, previous=previous)
                ctx = await layer.read(c, who, question, previous=previous, carry=said["carry"])
            return ctx, [{"query": question, "status": ctx.status, "reason": ctx.refusal_reason}]
        marker, ruled = SIGN_IN.set(hooks(who, uri, url_fut)), RULE.set(rule)
        try:
            task = asyncio.create_task(read())  # copies the context, so the read sees the hooks and the rule
        finally:
            SIGN_IN.reset(marker)
            RULE.reset(ruled)
        await asyncio.wait({task, url_fut}, return_when=asyncio.FIRST_COMPLETED)
        if url_fut.done():  # no usable token: the read waits for the callback while the page shows the button
            running.add(task)
            task.add_done_callback(ended)
            obs.note(outcome="refused", reason="sign_in_required")
            return {"sign_in": url_fut.result(), "request_id": trace.current()["id"]}
        try:
            ctx, passes = task.result()
        except AccessDenied as exc:
            raise HTTPException(403, str(exc))
        except Exception as exc:  # a fetch failure must not leak details (they can name Confluence URLs)
            log.warning("console read failed: %s", type(exc).__name__)
            raise HTTPException(502, "the read failed; try again")
        t1 = time.perf_counter()
        view = {"graph_pages": [], "related": {"code": [], "changes": [], "issues": []}}
        subject = " ".join(ctx.subject_terms)

        def look():  # in a worker thread with its own connection: the graph lookups never wait on the event loop
            store = handle.get() if (cfg.data / "graph.db").exists() else None
            allow = rule(store) if store else None  # this person's rule
            seen = rk.gather(store, allow, question, ctx.kind, ctx.topic, subject, ctx.live.get("seeds")) if store else view
            return seen, rk.clarify(store, allow, ctx, seen["related"])  # a vague request that reads fine as asked, about one subject, is answered
        clarify = None
        try:
            with trace.stage("related"):
                view, clarify = await asyncio.to_thread(look)
        except Exception as exc:  # the lists are a courtesy (as on /api/read): the finished read stands
            log.warning("related lists unavailable: %s", type(exc).__name__)
        live = set(ctx.seen) | {w["title"] for w in ctx.withheld}  # titles the live fetch under this person's token returned
        view["graph_pages"] = [p for p in view["graph_pages"] if p["title"] in live]  # a map title alone may name a restricted page
        if ctx.subject_terms:  # "picked" means used: a page of another product was set aside as evidence, so it is not listed as picked
            used = {s.title for s in ctx.sources}
            view["graph_pages"] = [p for p in view["graph_pages"] if p["title"] in used or on_subject(ctx.subject_terms, p["title"])]
        draft, final, note = "", None, None
        # a development or locating request: the model writes only from a page about the subject, never from the lists
        no_page = ctx.kind in ("dev_request", "locate") and not any(s.url for s in ctx.sources)
        if clarify or (ctx.status == "ok" and no_page):
            pass
        elif ctx.status == "ok" and not os.environ.get("KB_LLM"):
            note = "No answer model is connected on this deployment, so no answer was written. The evidence found is shown."
        else:
            try:
                if ctx.status == "ok":  # a follow-up is answered knowing what it follows (no extra model call); stage "answer" is generation's
                    asked = f"{question}\n(This follows the earlier question: {' / '.join(previous.splitlines())})" if previous else question
                    draft = await asyncio.to_thread(generation.generate_answer, asked, [(s.label, s.title, s.text) for s in ctx.sources])
                with trace.stage("check"):
                    g = await asyncio.to_thread(layer.guard, c, draft, ctx)
                final = {"status": g.status, "answer": g.answer, "refusal": g.refusal_reason,
                         "removed": [{"text": k.text, "why": k.reasons} for k in g.claims if not k.supported],
                         "claims": [{"text": k.text, "ok": k.supported, "why": k.reasons} for k in g.claims]}
            except Exception as exc:  # model outage: the evidence is still worth showing
                log.warning("console answer failed: %s", type(exc).__name__)
                note = "The model call failed, so no answer was written. The evidence found is shown."
        t2 = time.perf_counter()
        # ponytail: USAGE is process-wide, so tokens are approximate while questions overlap
        used = {k: generation.USAGE[k] - before[k] for k in before}
        answers[answer_id] = {"caller": caller, "sources": list(dict.fromkeys(s.title for s in ctx.sources)), "done": False}
        while len(answers) > OPEN_ANSWERS:
            answers.popitem(last=False)
        shape = {k: view[k] for k in ("touches", "owners", "nothing") if view.get(k)}
        if ctx.kind in ("dev_request", "locate"):
            shape["doc_line"] = rk.doc_line(subject, ctx.topic)
        if clarify:
            shape["clarify"] = clarify
        shape["outcome"] = rk.outcome(ctx.kind, final and final["status"], view["related"], clarify)
        cited = [s for s in ctx.sources if final and f"[{s.label}]" in (final["answer"] or "")] or (ctx.sources if ctx.status == "ok" else [])
        n = talks.add(caller, conversation.turn(said, cited, clarify))
        obs.note(outcome=obs.outcome_of(ctx, shape["outcome"], final and final["status"], bool(clarify), no_answer=note is not None),
                 sources=len(ctx.sources))
        return {**shape, "kind": ctx.kind, "subject": subject, "topic": ctx.topic,
                "answer_id": answer_id, "graph_pages": view["graph_pages"], "related": view["related"], "withheld": [{"title": w["title"], "verdict": w["verdict"]} for w in ctx.withheld],
                "set_aside": ctx.set_aside, "trust_note": ctx.trust_note,
                "retrieval": {"status": ctx.status, "refusal": ctx.refusal_reason,
                              "sources": [{"label": s.label, "title": s.title, "url": s.url, "relevance": s.relevance, "trust": s.trust, "text": s.text, "section": s.section}
                                          for s in ctx.sources]},
                "passes": passes, **({"live": ctx.live["notes"]} if ctx.live.get("notes") else {}), "draft": draft, "final": final, "note": note,
                "ms": {"retrieve": round((t1 - t0) * 1000), "answer": round((t2 - t1) * 1000)},
                "tokens": {"in": used["prompt"], "out": used["out"], "calls": used["calls"]},
                "model": os.environ.get("KB_LLM", "").split(":", 1)[-1] or None,
                "reply": conversation.reply(ctx, final, clarify, shape["outcome"], note),
                "conversation": {"turn": n, "followup": said["followup"], "resolved": said["resolved"], "subject": subject},
                "request_id": trace.current()["id"], "trace": obs.summary()}

    @app.post("/console/api/conversation/new")
    async def new_conversation(request: Request):
        talks.clear(hashlib.sha256(posted(request).encode()).hexdigest()[:16])
        return {"ok": True}

    @app.post("/console/api/feedback")
    async def feedback(request: Request):
        who = posted(request)
        raw = await request.body()
        try:
            if len(raw) > FEEDBACK_BODY_MAX:
                raise ValueError
            req = json.loads(raw)
            answer_id, verdict, comment = req["answer_id"], req["verdict"], req.get("comment", "")
            if (not isinstance(answer_id, str) or not ANSWER_ID.fullmatch(answer_id) or verdict not in ("correct", "wrong")
                    or not isinstance(comment, str) or len(comment) > COMMENT_MAX or not comment.isprintable()):  # one line, no control characters
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, f"send {{answer_id, verdict: correct|wrong, comment: up to {COMMENT_MAX} characters}}")
        caller = hashlib.sha256(who.encode()).hexdigest()[:16]
        shown = answers.get(answer_id)
        if not shown or shown["caller"] != caller:  # one message for unknown, forgotten and someone else's answer
            raise HTTPException(404, "this answer is no longer open for feedback")
        if shown["done"]:
            raise HTTPException(409, "feedback was already recorded for this answer")
        shown["done"] = True
        audit.append({"event": "kb_console_feedback", "decision": "allow", "caller": caller, "answer": answer_id,
                      "verdict": verdict, "comment": comment.strip(), "sources": shown["sources"]})
        return {"ok": True}

    @app.get("/console/callback")
    async def callback(request: Request, code: str = "", state: str = "", iss: str | None = None):
        who = identity(request)
        p = pending.get(state)
        # One message for unknown, expired, finished and someone else's sign-in: nothing to probe.
        if not p or not code or p.until < time.time() or p.fut.done() or p.user != who:
            raise HTTPException(400, "this sign-in link is not valid; start again from the console")
        p.fut.set_result(AuthorizationCodeResult(code=code, state=state, iss=iss))
        path = layer._token_file(who)
        for _ in range(80):  # the exchange runs in the waiting read; wait up to 20 s for the stored token
            if signed_in(path):
                forget(who)
                caller = hashlib.sha256(who.encode()).hexdigest()[:16]
                if "@" in who:  # an email to compare (X-Forwarded-User alone gives none): the account must be this person's
                    try:
                        owners = await token_owner(json.loads(path.read_text()).get("tokens"))
                    except (OSError, ValueError):
                        owners = set()
                    if who not in owners:  # another person's account, or an owner that cannot be told: fail closed
                        path.unlink(missing_ok=True)
                        audit.append({"event": "kb_console_sign_in", "decision": "deny", "caller": caller, "reason": "account is not the signed-in person's"})
                        return HTMLResponse(DONE.format(msg="That Atlassian account is not yours (its email is not the one you are "
                                                            "signed in to Databricks with), so it was not kept. Sign in with your own account"),
                                            status_code=403)
                audit.append({"event": "kb_console_sign_in", "decision": "allow", "caller": caller})
                return HTMLResponse(DONE.format(msg="Signed in, return to the console"))
            await asyncio.sleep(0.25)
        return HTMLResponse(DONE.format(msg="Sign-in received. If the console still asks you to sign in, try again"))

    @app.post("/console/api/sign-out")
    async def sign_out(request: Request):
        who = posted(request)
        layer._token_file(who).unlink(missing_ok=True)
        talks.clear(hashlib.sha256(who.encode()).hexdigest()[:16])  # signing out ends the conversation
        for k in [k for k, p in pending.items() if p.user == who]:
            pending.pop(k).fut.cancel()
        forget(who)
        return {"ok": True}

    @app.post("/console/api/code-token")
    async def save_code_token(request: Request):
        who = posted(request)
        raw = await request.body()
        try:
            if len(raw) > 2048:
                raise ValueError
            token = clean_token(json.loads(raw)["token"])
        except (ValueError, KeyError, TypeError):  # never echo the body: it holds the token
            raise HTTPException(400, "send {token}: your own code-host personal access token")
        login = await code_login(token)  # whose token it is; never stored without that
        caller = hashlib.sha256(who.encode()).hexdigest()[:16]
        if not login:
            audit.append({"event": "kb_console_code_token", "decision": "deny", "caller": caller, "reason": "code host did not accept the token"})
            raise HTTPException(400, "the code host did not accept that token (or could not be reached); nothing was saved")
        path = code_token_file(layer._token_file(who))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"token": token, "login": login}))
        path.chmod(0o600)
        forget(who)
        audit.append({"event": "kb_console_code_token", "decision": "allow", "caller": caller, "login": login})
        return {"ok": True, "login": login}

    @app.post("/console/api/code-token/remove")
    async def remove_code_token(request: Request):
        who = posted(request)
        code_token_file(layer._token_file(who)).unlink(missing_ok=True)
        forget(who)
        return {"ok": True}
