"""Shared KB access layer: the default path between every agent, Confluence,
and the content Confluence returns. No agent talks to Confluence directly.

    agent --(SVID + user)--> AgentKBLayer.read() --(user's own grant)--> Confluence
                                 |  1 authorize   identity + policy, before any fetch
                                 |  2 fetch       live, read-only, under the user's token
                                 |  3 scan        every page: malware, exploit, secrets, injection
                                 |  4 retrieve    chunk/embed/hybrid/rerank + evidence gate
                                 |                (only for agents whose profile allows RAG)
                                 v
    agent <---- KBContext (cleared sources S1..Sn, or a refusal)
    agent ----> AgentKBLayer.guard(answer, context)  cite/anchor/judge, unsupported removed
    agent ----> AgentKBLayer.remember(...) / recall(...)   episodic + semantic memory
                (kb.memory; own grant kb.memory/write|read; facts dropped when their page changes)

Every step is written to the hash-chain audit log, allow or deny.

Profiles follow each calling agent's needs: only the requirements agent
does retrieval; the others get whole cleared pages and, if their LLM writes
text from them, the answer guard. Confluence access itself is default-deny in
data/zerotrust_policy.json (resource kb.confluence, action read): an agent is
let through only once its BRD confirms Confluence as a source.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable

from cryptography import x509

from kb import generation, products, trace
from kb.audit_log import HashChainLogger
from kb.obs import reason_code
from kb.embedding_storage import LocalVectorStore, build_payload, embed_many
from kb.confluence_search import named_titles, quotes, requirement_to_terms, title_hits
from kb.dlp_scan import redact
from kb.file_intake import MIME, IntakeRefused, extract
from kb.memory import MemoryStore, source_key
from kb.ocr import OCR, available as ocr_available, image_text, with_figure_text
from kb.grounding import EVIDENCE_GATE, GroundingResult, enforce, evidence_gate
from kb.organization import BM25Index, route_chunks
from kb.page_trust import arbitrate
from kb.question import Analysis, analyse, on_subject, spellfix as _spellfix, unknown_names as _unknown_names
from kb.reranking import local_rank as _local_rank, rerank
from kb.security_validation import IngestionArtifact, Verdict, validate_artifact
from kb.passages import TEST_FILE as _TEST_FILE, _artifact, _ranked_on, _section, embedding_text, passages  # noqa: F401  (re-exported)
from kb.understanding import sections
from kb.zerotrust.gateway import AccessDenied, KBGateway

log = logging.getLogger(__name__)
Fetch = Callable[[str, int, Path], Awaitable[dict]]
# KB_QUESTION_MODEL=1: one extra model call refines the rules' reading of the request (kb.question). Default off, see read().
QUESTION_MODEL = "KB_QUESTION_MODEL"
# Pages read live per request for the retrieval agent: graph + vector picks and the search's slots, their passages ranked in
# memory. Wider reads find the answer page more often without storing anything: on the 50-question manual the answer page was
# among the pages read for 31/40 at 10, 34/40 at 20, 37/40 at 30 and 37/40 at 40 (stand-in ranker), so 30.
READ_PAGES = max(1, int(os.environ.get("KB_READ_PAGES", "30")))
# KB_RERANK_RETRY=1: a second hosted re-rank on the request's topic words when the first scores nothing over the gate.
# KB_ESCALATE: a second look only on a miss. When the first pass would end in "not found" for thin evidence, one round of the
# retrieval loop (kb.agentic.explore: one model call over the map's contents, opened pages read live) and one re-rank run;
# its evidence must clear agentic.RETRY_GATE. Ordinary requests never pay for it. Default chosen by measurement (eval/README.md).
ESCALATE, ESCALATE_SECONDS = "KB_ESCALATE", 40
# "my notifier", "our existing codebase": a development or locating request about the person's own system names no product
# in words, but the repositories the person sees in the map are their system: their products are the ones named.
_OWN_SYSTEM = re.compile(r"\b(?:my|our)\b|\b(?:existing|current)\s+(?:code|codebase|setup|system|app|application|project|repo)", re.I)
RERANK_RETRY = "KB_RERANK_RETRY"
SHORTLIST = 20  # hybrid candidates handed to the re-ranker
GRAPH_LEAD = int(os.environ.get("KB_GRAPH_LEAD", "0"))  # graph's top pages whose every passage is re-ranked
LEAD_CAP = 60  # bound on those passages (re-ranker prompt size)
# plus the best keyword matches over every fetched passage (prose included). 20, was 10: ten pages picked by
# meaning hold 300-500 look-alike passages, and on held-out set 4 the answer passage of a fetched page made
# the shortlist for 25/34 questions at 10 and 30/34 at 20 (40/40 on held-out 3 either way).
KEYWORD_EXTRA = 20
PER_PAGE = 2
# A page may supply at most this many passages once the request has a subject and another on-subject page also has
# passages above the evidence gate. 3 of the default 6: always room for a second page, and a page rarely needs more.
SUBJECT_PAGE_CAP = 3
SCAN_TTL = 24 * 3600  # an unchanged page is not re-scanned for a day; then again, so new signatures apply
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\ufeff]")  # same set the injection scan flags
# A setting/identifier the request asks about ("shared_buffers", "maxClientConn", "GOMEMLIMIT") must
# appear in the evidence: a page on the same topic without it can't answer and must not look as if it can.
_SETTING = re.compile(r"\b[A-Za-z]+(?:_[A-Za-z0-9]+)+\b|\b[a-z]+[A-Z][A-Za-z0-9]*\b|\b[A-Z]{6,}[A-Z0-9_]*\b")
# "the complete HLD ... from the CronJobs design": a whole-document request has no single answering passage.
_WHOLE = re.compile(r"\b(?:complete|entire|whole|full|end-to-end)\b", re.I)


@dataclass(frozen=True)
class AgentProfile:
    retrieval: bool  # chunk + rank + evidence gate (RAG); False = whole cleared pages
    answer_guard: bool  # the agent's LLM writes text from KB content -> verify every sentence
    max_pages: int = 10
    top_k: int = 6


# Keyed by the last segment of the agent's SPIFFE ID (spiffe://<domain>/agent/<name>).
# An orchestrating agent is absent on purpose: it does no retrieval.
PROFILES: dict[str, AgentProfile] = {
    "intake-agent": AgentProfile(retrieval=True, answer_guard=True, max_pages=READ_PAGES),
    "test-agent": AgentProfile(retrieval=False, answer_guard=True),
    "agent-3": AgentProfile(retrieval=False, answer_guard=True),
    "agent-4": AgentProfile(retrieval=False, answer_guard=False),
    "agent-5": AgentProfile(retrieval=False, answer_guard=False),
    "agent-6": AgentProfile(retrieval=False, answer_guard=False),
    "agent-7": AgentProfile(retrieval=False, answer_guard=False),
    "agent-8": AgentProfile(retrieval=False, answer_guard=True),
    "agent-9": AgentProfile(retrieval=False, answer_guard=True),
    "agent-10": AgentProfile(retrieval=False, answer_guard=False),
    "agent-11": AgentProfile(retrieval=False, answer_guard=True),
}


@dataclass
class Source:
    label: str  # S1, S2, ... - what the agent's LLM cites
    title: str
    url: str | None
    text: str
    relevance: float | None = None  # re-ranker score, retrieval agents only
    trust: str = "normal"  # kb.page_trust level of its page: trusted | normal | doubtful
    on_subject: bool = True  # False: its page is not about the request's subject; the guard drops sentences resting on it
    section: dict | None = None  # {"text", "anchor", "url"?}: the page section the graph lookup matched, when it matched one
    page_id: str | None = None  # the page's id: a conversation carries the pages its answers cited to the next turn's read
    space: str = ""  # kb.products: the product (space) the page documents, from the map


@dataclass
class KBContext:
    agent: str
    user: str
    status: str  # ok | refused
    sources: list[Source] = field(default_factory=list)
    withheld: list[dict] = field(default_factory=list)  # pages a scan quarantined/rejected
    masked: list[str] = field(default_factory=list)  # page ids kept after possible secrets were masked
    refusal_reason: str | None = None
    page_versions: dict[str, str] = field(default_factory=dict)  # source_key -> content hash, as read
    question: str = ""  # the request as read; the answer guard lets the answer restate its terms
    seen: list[str] = field(default_factory=list)  # titles of the cleared pages this read looked at
    thin_evidence: bool = False  # refused at the evidence gate: the only refusal kb.agentic may retry
    set_aside: list[dict] = field(default_factory=list)  # {title, reasons, in_favour_of}: outdated-looking pages passed over for a better one
    trust_note: str = ""  # the only evidence comes from a page that looks outdated, and why
    subject_terms: list[str] = field(default_factory=list)  # kb.question: words of what the request is about; [] = names none
    unnamed: list[str] = field(default_factory=list)  # the words of a guessed subject that named nothing that exists (not a filter; clarify asks about it)
    topic: str = ""  # kb.question: what is asked about the subject
    kind: str = "doc_question"  # kb.question: doc_question | dev_request | locate | vague
    graph_hit: bool = False  # the graph supplied on-subject code, commits or tickets among the passages read (kb.agentic does not retry for a documentation page then)
    products: list[str] = field(default_factory=list)  # kb.products: the spaces the evidence came from when it was asked back
    live: dict = field(default_factory=dict)  # the fetch's live searches: {seeds: map ids found live, notes}; ids and scores only, kept out of the sealed context
    read_spaces: list[str] = field(default_factory=list)  # spaces of the cleared pages (map data): what a "not found" says it looked at
    escalated: bool = False  # the second look on a miss ran (see ESCALATE) and its evidence was used

    def as_sources(self) -> dict[str, str]:
        return {s.label: s.text for s in self.sources}


def _masked(page: dict) -> dict:
    """Possible secrets masked and zero-width characters stripped: the same page text always gives the same copy."""
    clean = lambda t: _ZERO_WIDTH.sub("", redact(t))  # noqa: E731
    return page | {"title": clean(page["title"]), "body": clean(page["body"])}


def _fresh(page: dict) -> bool:
    """Content read live for this request only: code lines, or a page only a model-written search found (kb.intelgraph_fetch)."""
    return bool(page.get("code") or page.get("live"))


def _default_fetch(question: str, max_pages: int, token_file: Path) -> Awaitable[dict]:
    from kb.confluence_connector import fetch_by_ids, fetch_pages  # imported lazily: needs the MCP SDK
    from kb.intelgraph_fetch import from_env

    async def search(q: str, n: int, tok: Path) -> dict:
        return await fetch_pages(q, max_pages=n, token_file=tok)
    # INTELGRAPH_URL set: intelgraph picks pages and code first, the search fills the rest.
    return from_env(search, fetch_by_ids)(question, max_pages, token_file)


class AgentKBLayer:
    def __init__(self, gateway: KBGateway, audit: HashChainLogger, token_dir: Path, fetch: Fetch = _default_fetch,
                 memory: MemoryStore | None = None, ocr: OCR | None = None, names=None, repos=None):
        self._names = names  # (subject words) -> does the graph hold something of that name; None: no graph to ask
        self._repos = repos  # () -> names of the repositories the asking person sees in the map; None: no graph
        self._gateway = gateway
        # OCR reads scanned uploads and the text inside page diagrams; without the engine both are skipped.
        self._ocr = ocr if ocr is not None else (image_text if ocr_available() else None)
        self._audit = audit
        self._token_dir = token_dir
        self._fetch = fetch
        self._memory = memory
        self._scanned: dict[str, tuple[float, tuple]] = {}  # content sha256 -> (when, (verdict, findings, masked)): no page text

    def _agent(self, agent_cert: x509.Certificate, resource: str, action: str) -> str:
        spiffe_id = self._gateway._authorize(agent_cert, resource=resource, action=action)
        return spiffe_id.path.rstrip("/").rsplit("/", 1)[-1]

    def _profile(self, agent_cert: x509.Certificate) -> tuple[str, AgentProfile]:
        # Authorize BEFORE any fetch: a denied caller never costs a Confluence call.
        name = self._agent(agent_cert, "kb.confluence", "read")
        if name not in PROFILES:
            self._audit.append({"event": "kb_layer_read", "decision": "deny", "agent": name, "reason": "no profile"})
            raise AccessDenied(f"{name} has no KB access profile")
        return name, PROFILES[name]

    def _token_file(self, user: str) -> Path:
        # One token file per user: Confluence itself enforces what that person may open.
        return self._token_dir / f"{hashlib.sha256(user.encode()).hexdigest()[:32]}.json"

    def _scan(self, page: dict) -> tuple[Verdict, dict, list[str], bool]:
        """Scan a page once per content version: the same bytes get the same verdict, so a
        page read again within SCAN_TTL reuses it (logged as a reuse, never silently). Only the verdict is kept:
        a hit needs the very bytes this person's own fetch just returned, and a masked copy is made again from them."""
        key = hashlib.sha256(_artifact(page).content).hexdigest()
        hit = self._scanned.get(key)
        if hit and time.time() - hit[0] < SCAN_TTL:
            verdict, findings, masked = hit[1]
            self._audit.append({"event": "scan_reused", "artifact_id": f"confluence-{page['id']}",
                                "content_sha256": key, "verdict": verdict.value})
            return verdict, _masked(page) if masked else page, findings, masked
        result = self._scan_now(page)
        self._scanned[key] = (time.time(), (result[0], result[2], result[3]))
        return result

    def _scan_now(self, page: dict) -> tuple[Verdict, dict, list[str], bool]:
        """If the only problems are possible secrets (sample tokens, random-looking strings) or invisible
        zero-width characters, mask/strip them and scan again instead of losing the page. Stripped,
        zero-width characters can hide nothing; real injection wording still fails the second scan."""
        def check(p: dict):
            return validate_artifact(_artifact(p), self._audit)
        result = check(page)
        fixable = lambda f: f.check == "sensitive_data" or f.detail.startswith("zero-width")
        if result.verdict == Verdict.QUARANTINED and all(fixable(f) for f in result.findings):
            masked = _masked(page)
            again = check(masked)
            if again.verdict == Verdict.CLEARED:
                return again.verdict, masked, [f.detail for f in result.findings], True
        return result.verdict, page, [f.detail for f in result.findings], False

    def _attach(self, files: list[tuple[str, bytes]]) -> tuple[list[dict], list[dict]]:
        """Attached files -> (pages to scan like Confluence pages, refusals). The raw bytes
        are scanned here (malware, exploit shapes); the text goes through _scan with the pages.
        Held in memory for this call only: nothing is stored (data-residency safe)."""
        pages, refused = [], []
        for name, data in files:
            file_id = f"upload-{hashlib.sha256(data).hexdigest()[:12]}"
            try:
                got = extract(name, data, self._ocr)
            except IntakeRefused as exc:
                refused.append({"id": file_id, "title": name, "verdict": "refused", "findings": [str(exc)]})
                continue
            raw = validate_artifact(IngestionArtifact(artifact_id=f"{file_id}-raw", filename=got.name, source="upload",
                                                      content=data, declared_content_type=MIME[got.kind]), self._audit)
            if raw.verdict != Verdict.CLEARED:
                refused.append({"id": file_id, "title": name, "verdict": raw.verdict.value,
                                "findings": [f.detail for f in raw.findings]})
                continue
            pages.append({"id": file_id, "title": got.name, "url": None, "body": got.text, "attached": True})
        return pages, refused

    async def _analyse(self, question: str, previous: str | None, cleared: list[dict]) -> Analysis:
        """What the request is about (kb.question). Rules always; one short model call only with KB_LLM and KB_QUESTION_MODEL=1.
        A follow-up with no subject of its own takes the subject of the earlier request; one too vague on its own, its kind."""
        chat = generation.chat if os.environ.get("KB_LLM") and os.environ.get(QUESTION_MODEL, "0") == "1" else None
        ask = lambda q: analyse(_spellfix(q, cleared), chat)  # noqa: E731  (a misspelt subject is fixed against the pages' own words)
        an = await asyncio.to_thread(ask, question) if chat else ask(question)
        if previous and (not an.subject_terms or an.kind == "vague"):
            before = await asyncio.to_thread(ask, previous) if chat else ask(previous)
            if not an.subject_terms:
                an = replace(an, subject=before.subject, subject_terms=before.subject_terms)
            if an.kind == "vague":  # "who does it page?" leans on the request it follows: its kind, and its topic beside this one's words
                an = replace(an, kind=before.kind, topic=" ".join(dict.fromkeys(f"{an.topic} {before.topic}".split())))
        if an.subject_terms and self._names and "(subject:" not in question and not any(
                on_subject(an.subject_terms, p["title"]) for p in cleared if not (p.get("code") or p.get("graph"))) \
                and await asyncio.to_thread(self._names, an.subject_terms) is False:
            an = replace(an, subject_terms=(), topic=" ".join(dict.fromkeys(f"{an.topic} {an.subject}".split())))
        return an

    async def read(self, agent_cert: x509.Certificate, user: str, question: str, previous: str | None = None,
                   files: list[tuple[str, bytes]] = (), search_query: str | None = None, analysis: Analysis | None = None,
                   carry: dict | None = None) -> KBContext:
        """previous: the earlier request in the same conversation. A follow-up
        ("now add negative test cases for it") carries no topic of its own.
        files: (name, bytes) the user attached to this request; needs the kb.upload/write grant.
        search_query: other words to find pages with (kb.agentic). It reaches the fetch and nothing else:
        naming, ranking, the evidence gate and the answer guard all judge the request as the user wrote it.
        analysis: the request's analysis from an earlier read of the same request (kb.agentic): not asked of the model again.
        carry: a follow-up's conversation (kb.conversation): {"pages": ids the earlier answers cited, read again live in the same
        batch; "spaces": their products, which stand for the product when the follow-up names none}."""
        from kb.intelgraph_fetch import CARRY
        name, profile = self._profile(agent_cert)
        if files:
            self._agent(agent_cert, "kb.upload", "write")  # before any intake work
        query = f"{previous}\n{question}" if previous else question
        marker = CARRY.set([str(i) for i in (carry or {}).get("pages", [])])
        try:
            fetched = await self._fetch(search_query or query, profile.max_pages, self._token_file(user))
        finally:
            CARRY.reset(marker)
        attached, withheld = self._attach(list(files))

        masked: list[str] = []

        def scan_all(pages: list[dict]) -> list[dict]:  # CPU and subprocess work: off the event loop, so other requests keep moving
            cleared = []
            for page in pages:
                if self._ocr and page.get("images"):  # figure text joins the page before it is scanned
                    page = page | {"body": with_figure_text(page["body"], page["images"], self._ocr)}
                # Read live and held for this request only (code lines, pages only a model-written search found): never cached.
                verdict, page, findings, was_masked = self._scan_now(page) if _fresh(page) else self._scan(page)
                if verdict == Verdict.CLEARED:
                    cleared.append(page)
                    if was_masked:
                        masked.append(page["id"])
                else:
                    withheld.append({"id": page["id"], "title": page["title"], "verdict": verdict.value, "findings": findings})
            return cleared
        with trace.stage("scan"):
            cleared = await asyncio.to_thread(scan_all, [*attached, *fetched["pages"]])

        an = analysis or (await self._analyse(question, previous, cleared) if profile.retrieval else Analysis())
        loop: dict = {}
        if profile.retrieval and search_query is None and an.kind == "doc_question" and fetched.get("explore"):
            # kb.agentic.explore: a model may open offered items or search again; what it adds is scanned here like any page
            # and then judged by everything below, unchanged. No model / any failure: nothing added. Development and
            # locating requests are answered with the graph's lists, and a vague one with a question: no loop for them.
            from kb import agentic
            more, loop = await agentic.explore(question, cleared, fetched["explore"], lambda ps: asyncio.to_thread(scan_all, ps))
            cleared += more
        ctx = await self._decide(agent_cert, name, user, profile, question, query, an, cleared, withheld, masked, fetched, carry)
        if (profile.retrieval and ctx.thin_evidence and an.kind == "doc_question" and search_query is None and not loop
                and fetched.get("explore") and os.environ.get(ESCALATE, "1") == "1"):
            # The second look, on a miss only: one loop round over the map's contents, then the same judging again.
            from kb import agentic
            with trace.stage("escalate"):
                trace.count("escalations")
                until = time.monotonic() + ESCALATE_SECONDS  # one cap over the look, its scan and its second re-rank
                more, loop = await agentic.explore(question, cleared, fetched["explore"], lambda ps: asyncio.to_thread(scan_all, ps),
                                                   rounds=1, seconds=ESCALATE_SECONDS)
                try:
                    again = more and await asyncio.wait_for(self._decide(agent_cert, name, user, profile, question, query, an, cleared + more,
                                                                         withheld, masked, fetched, carry), max(0.1, until - time.monotonic()))
                except TimeoutError:
                    trace.count("escalation_timeouts")
                    again = None
                if again:
                    best = max((s.relevance or 0.0 for s in again.sources), default=0.0)
                    if again.status == "ok" and best >= agentic.RETRY_GATE:  # a second draw clears a higher bar than the first
                        ctx, ctx.escalated = again, True
                        trace.count("escalations_answered")
        self._audit.append({"event": "kb_layer_read", "decision": "allow", "agent": name,
                            "user_hash": hashlib.sha256(user.encode()).hexdigest()[:16], "status": ctx.status,
                            "pages": len(fetched["pages"]), "attached": [p["id"] for p in attached], "withheld": [w["id"] for w in withheld], "masked": masked,
                            "sources": [s.title for s in ctx.sources], "reason": reason_code(ctx.refusal_reason),
                            **({"search_query_words": len(search_query.split())} if search_query else {}),  # counts, never model-written words
                            **({"loop": {**loop, "searches": len(loop.get("searches", []))}} if loop else {}),
                            **({"escalated": True} if ctx.escalated else {}),
                            **({"shared_read": True} if fetched.get("shared_read") else {}),  # fixed marker: the stored key read these pages
                            **({"trust": {"set_aside": [a["title"] for a in ctx.set_aside], "note": bool(ctx.trust_note)}}
                               if ctx.set_aside or ctx.trust_note else {})})
        return ctx

    async def _decide(self, agent_cert, name: str, user: str, profile: AgentProfile, question: str, query: str, an: Analysis, cleared: list[dict],
                      withheld: list[dict], masked: list[str], fetched: dict, carry: dict | None) -> KBContext:
        """The pages read -> the context: sources that answer, or a refusal. Run once per read, again for the second look."""
        ctx = KBContext(agent=name, user=user, status="ok", withheld=list(withheld), masked=masked, question=question, live=fetched.get("live") or {},
                        seen=[p["title"] for p in cleared], page_versions={
            source_key(p["title"], p.get("url")): hashlib.sha256(p["body"].encode()).hexdigest() for p in cleared})
        if self._memory is not None:
            self._memory.drop_stale(name, user, ctx.page_versions)  # a changed page invalidates its facts
        ctx.subject_terms, ctx.topic, ctx.kind = list(an.subject_terms), an.topic, an.kind
        ctx.unnamed = (an.subject or "").split() if not an.subject_terms else []
        # Files the user attached to this request are named by that act.
        named = set(named_titles(query, [p["title"] for p in cleared]))
        if an.subject_terms and an.kind in ("dev_request", "locate"):  # a page whose title the request's words merely fill ("Add User Feature") is named only if it is about the subject
            named = {p["title"] for p in cleared if p["title"] in named and on_subject(an.subject_terms, p["title"], p["body"])}
        named |= {p["title"] for p in cleared if p.get("attached")}  # files the user attached to this request are named by that act
        # Evidence must be about what was asked. Pages the request names and files the user attached are exempt.
        pool = cleared
        if an.subject_terms and not named:
            pool = [p for p in cleared if p.get("attached") or on_subject(an.subject_terms, p["title"], p["body"])]
        spaces = products.named(query, cleared)  # the request names a product: other products' pages are not evidence
        if not spaces and an.kind in ("dev_request", "locate") and _OWN_SYSTEM.search(question) and self._repos:
            spaces = products.named(" ".join(await asyncio.to_thread(self._repos)), cleared)  # "my codebase": the person's repositories
        if not spaces and carry and carry.get("spaces"):  # a follow-up naming no product stays on the conversation's
            spaces = set(carry["spaces"]) & {products.space(p) for p in cleared}
        ctx.read_spaces = sorted({products.space(p) for p in cleared} - {""})
        pool = products.keep_named(pool, spaces)
        if an.kind == "doc_question":  # a test asserts what the code does today; for a documentation question it is not evidence
            pool = [p for p in pool if not (p.get("code") and _TEST_FILE.search(p["title"]))]
        from_graph = lambda p: bool(p.get("code") or p.get("graph"))  # noqa: E731  (code, commit or ticket passage, not a page)
        ctx.graph_hit = any(from_graph(p) for p in pool)
        # Development and locating requests are answered with the lists, never with prose written from these passages, so
        # when only graph passages are left they are ranked by the local model: no hosted re-rank call for them.
        graph_only = an.kind in ("dev_request", "locate") and bool(pool) and all(from_graph(p) for p in pool)
        if profile.retrieval and named and _WHOLE.search(question):
            ctx.sources = [Source(f"S{i}", p["title"], p.get("url"), p["body"], page_id=p["id"], space=products.space(p))
                           for i, p in enumerate((p for p in cleared if p["title"] in named), 1)]
        elif profile.retrieval and (unknown := _unknown_names(question, cleared + withheld)):
            # No page read mentions it: other search words will not either, so kb.agentic does not retry.
            ctx.status = "refused"
            ctx.refusal_reason = f"the request names {', '.join(unknown)}, which no page read mentions"
        elif profile.retrieval and cleared and not pool:
            # Retryable (thin_evidence, unless a scan withheld something): the search words, not the request, may
            # have fetched the wrong pages, and kb.agentic proposes other words; a retry still has to clear RETRY_GATE.
            ctx.status, ctx.thin_evidence = "refused", not withheld
            ctx.refusal_reason = f'no page read is about "{an.subject or " ".join(an.subject_terms) or ", ".join(sorted(spaces))}"'
        elif profile.retrieval:
            lead_pages = [p["page_id"] for p in (fetched.get("located") or {}).get("pages", [])[:GRAPH_LEAD]]
            ctx.sources = await asyncio.to_thread(  # embedding and the hosted re-rank call block: never on the event loop
                self._retrieve, agent_cert, _spellfix(_ranked_on(question, query), cleared), pool, profile.top_k, named, lead_pages,
                an if an.subject_terms and not named else None, graph_only)
            best = max((s.relevance for s in ctx.sources), default=0.0)
            # A page the request names is the evidence the user asked for, even when its
            # wording shares little with the request ("HA CI DB" vs "PostgreSQL HA").
            evidence = "\n".join(s.text for s in ctx.sources).lower()
            absent = [t for t in dict.fromkeys(_SETTING.findall(question)) if t.lower() not in evidence]
            # Not also passed on embedding similarity: on the 88-question replay bge cosine was 0.74-0.82
            # for rescued answers AND for leaked trap questions, and turned 8 refusals into wrong-page
            # answers on the search-only route. kb.memory's 0.665 bar does not transfer to page passages.
            if not named and not evidence_gate(best):
                # a page or file the scans withheld may be what was asked for: a security verdict, not thin evidence
                ctx.status, ctx.sources, ctx.thin_evidence = "refused", [], not withheld
                ctx.refusal_reason = f"evidence gate: best passage relevance {best:.2f} < {EVIDENCE_GATE}"
                if withheld and not cleared:  # nothing was ranked at all: say why, not "relevance 0.00"
                    ctx.refusal_reason = f"the security scans withheld all {len(withheld)} pages found; none could be read"
            elif absent:
                ctx.status, ctx.sources = "refused", []
                ctx.refusal_reason = f"the request asks about {', '.join(absent)}, which no cleared passage contains"
            elif not named and not spaces and (mixed := products.mixed(ctx.sources)):
                ctx.status, ctx.sources, ctx.products = "refused", [], mixed  # asked back (kb.request_kinds.clarify offers the products)
                ctx.refusal_reason = f"the evidence comes from more than one product ({', '.join(ctx.products)}): which one is meant?"
        else:
            # Whole pages, but only the ones the request names: an unrelated page must
            # not reach the agent as a success (external lab review, gap 9).
            terms = requirement_to_terms(query)
            hits = {p["id"]: title_hits(terms, p["title"]) for p in cleared}
            top = max(hits.values(), default=0)
            # A strong match: two title words, or 30% of the request's terms. One shared
            # word ("job") is how unrelated pages reached the agent as a success.
            strong = top >= 2 or (top and top / len(terms) >= 0.3)
            quoted = [p for p in cleared if quotes(query, p["body"])]  # the request quotes a caption or heading
            picked = [p for p in cleared if p.get("attached") or (p in quoted if quoted else strong and hits[p["id"]] == top)]
            ctx.sources = [Source(f"S{i}", p["title"], p.get("url"), p["body"]) for i, p in enumerate(picked, 1)]
            if cleared and not picked:
                ctx.status = "refused"
                ctx.refusal_reason = "no fetched page title matches the request; name the page or design"
        if profile.retrieval and ctx.status == "ok" and ctx.sources and ctx.sources[0].relevance is not None and not named:
            ctx.sources, ctx.set_aside, ctx.trust_note = arbitrate(ctx.sources, cleared, EVIDENCE_GATE)
        if not ctx.sources and ctx.status == "ok":
            ctx.status, ctx.refusal_reason = "refused", "no cleared Confluence content for this question"
        return ctx

    def _retrieve(self, agent_cert, question: str, cleared: list, top_k: int, named: set[str] = frozenset(),
                  lead_pages: list[str] = (), subject: Analysis | None = None, local: bool = False) -> list[Source]:
        """subject: the request's analysis when it names one (cleared is then already only the pages about it)."""
        with trace.stage("rank"):  # in memory: passages of every page read, embedded and keyword-indexed, best ones shortlisted
            store, bm25 = LocalVectorStore(), BM25Index()
            page_of = {f"confluence-{p['id']}": p for p in cleared}
            routed = passages(cleared)
            text_by_id = {c.chunk_id: c.text for _, c, _ in routed}
            # Every passage was read live for this request: embedded for it only, never cached or written (map-only rule)
            vectors = embed_many([embedding_text(a, c) for a, c, _ in routed], keep=False)
            for (artifact, chunk, doc_type), vector in zip(routed, vectors):
                store.upsert(chunk.chunk_id, vector, build_payload(artifact, chunk, doc_type))
            bm25.build(route_chunks([(c, d) for _, c, d in routed])[1])
            # The gateway re-checks kb.retrieval/retrieve: RAG is a separate grant from Confluence read.
            shortlist = self._gateway.retrieve(agent_cert, question, store, bm25, top_k=SHORTLIST)
            if os.environ.get("KB_PROSE_KEYWORDS", "1") == "1":
                # Prose gets no keyword index (index scope is Java/SQL/YAML), so a passage holding the exact
                # term the user typed could miss an embedding-only shortlist. Keyword-match every fetched
                # passage and add the best hits; the re-ranker then judges both lists together.
                words = BM25Index()
                words.build([c for _, c, _ in routed])
                have = {cid for cid, _, _ in shortlist}
                payload = {c.chunk_id: build_payload(a, c, d) for a, c, d in routed}
                shortlist += [(cid, 0.0, payload[cid]) for cid, _ in words.search(question, top_k=KEYWORD_EXTRA) if cid not in have]
        if lead_pages:
            # The graph's best pages: every passage is a candidate. Passage similarity alone let look-alike
            # passages from other pages crowd the right page out of the shortlist. Only worth it with a
            # re-ranker strong enough to pick from the extra candidates (KB_GRAPH_LEAD, default off).
            have = {cid for cid, _, _ in shortlist}
            lead = {str(x) for x in lead_pages}
            shortlist += [(c.chunk_id, 0.0, build_payload(a, c, d)) for a, c, d in routed
                          if str(page_of[a.artifact_id]["id"]) in lead and c.chunk_id not in have][:LEAD_CAP]
        if named:  # every passage of a page the request names is a candidate, and only those
            shortlist = [(c.chunk_id, 0.0, build_payload(a, c, d)) for a, c, d in routed if page_of[a.artifact_id]["title"] in named]
        # The re-ranker reads each passage under its page title (contextual retrieval): a
        # passage deep in "Application resiliency patterns" rarely repeats the page's name.
        titled = {c.chunk_id: f"{page_of[a.artifact_id]['title']}\n\n{c.text}" for a, c, _ in routed}
        out = []
        scope = {"subject": subject.subject, "topic": subject.topic} if subject else {}  # the re-ranker scores for THIS subject
        rank = _local_rank if local else rerank
        with trace.stage("rerank"):
            ranked = rank(question, shortlist, titled, len(shortlist), **scope)
        best = max((r for _, r, _ in ranked), default=0.0)
        hosted = not local and os.environ.get("KB_RERANKER", "").startswith("llm:")  # a retry would be a second model call
        if best < EVIDENCE_GATE and (not hosted or os.environ.get(RERANK_RETRY, "0") == "1"):
            # An instruction-worded request ("Fix needed: ... Create the fix design from
            # the rate limiting runbook") can score near 0 on the right page; retry on its
            # topic words alone. Only as a fallback: topic-only ranking picked worse
            # passages for requests the full wording already handled (external lab replay).
            with trace.stage("rerank"):
                ranked = rank(" ".join(requirement_to_terms(question, max_terms=30)), shortlist, titled, len(shortlist), **scope)
            log.info("re-rank retry on topic words: best %.2f -> %.2f", best, max((r for _, r, _ in ranked), default=0.0))
        # A named page's opening passage says what the page is; a design built "from" it needs it.
        lead: dict[str, str] = {}  # artifact -> its first passage with more than the bare title line
        for a, c, _ in routed:
            title = page_of[a.artifact_id]["title"]
            if title in named and c.text.strip() != title:
                lead.setdefault(a.artifact_id, c.chunk_id)
        leads = set(lead.values())
        ranked = [r for r in ranked if r[0] in leads] + [r for r in ranked if r[0] not in leads]
        terms = requirement_to_terms(question)
        if not named and sum(title_hits(terms, p["title"]) >= 2 for p in cleared) >= 2:
            # Several pages each carry part of the request ("retry ... circuit breaker"): at most
            # PER_PAGE passages each, so one of them can't fill every slot. A single-topic request
            # keeps its best passages even when they all sit on one page.
            per_page: Counter[str] = Counter()
            kept, over = [], []
            for r in ranked:
                per_page[r[2]["artifact_id"]] += 1
                (kept if per_page[r[2]["artifact_id"]] <= PER_PAGE else over).append(r)
            # Diversity reorders strong passages; it never lets a passage below the evidence gate
            # push out one above it (a 0.66 answer passage lost to 0.03 filler from other pages).
            strong = lambda r: r[1] >= EVIDENCE_GATE
            ranked = ([r for r in kept if strong(r)] + [r for r in over if strong(r)]
                      + [r for r in kept if not strong(r)])
        if subject and len({r[2]["artifact_id"] for r in ranked if r[1] >= EVIDENCE_GATE}) > 1:
            # Another page has passages above the gate too: no page fills every slot. Best-ranked kept, order unchanged.
            used: Counter[str] = Counter()
            capped = []
            for r in ranked:
                used[r[2]["artifact_id"]] += 1
                if used[r[2]["artifact_id"]] <= SUBJECT_PAGE_CAP:
                    capped.append(r)
            ranked = capped
        ranked = ranked[:top_k]
        under = sections([c for _, c, _ in routed])  # each passage's own heading, from the page as read now
        for i, (chunk_id, relevance, payload) in enumerate(ranked, 1):
            page = page_of[payload["artifact_id"]]
            out.append(Source(f"S{i}", page["title"], page.get("url"), text_by_id[chunk_id], round(relevance, 4),
                              section=_section(page, under.get(chunk_id)), page_id=page["id"], space=products.space(page)))
        return out

    def guard(self, agent_cert: x509.Certificate, answer: str, context: KBContext) -> GroundingResult:
        """Run on the agent's LLM output before it leaves the agent. Agents whose
        profile has no LLM writing from KB content get the answer back unchanged."""
        name, profile = self._profile(agent_cert)
        if context.status != "ok":
            result = GroundingResult("refused", "", [], context.refusal_reason)
        elif not profile.answer_guard:
            result = GroundingResult("answered", answer, [])
        else:
            result = enforce(answer, context.as_sources(), context.question, {s.label: s.title for s in context.sources},
                             tuple(context.subject_terms), {s.label for s in context.sources if not s.on_subject})
        self._audit.append({"event": "kb_layer_guard", "agent": name, "status": result.status,
                            "claims": len(result.claims), "removed": sum(not c.supported for c in result.claims),
                            "reason": reason_code(result.refusal_reason)})
        return result

    def remember(self, agent_cert: x509.Certificate, user: str, question: str, context: KBContext,
                 result: GroundingResult) -> dict:
        """Record the guarded outcome as an episode; its verified claims become facts."""
        name = self._agent(agent_cert, "kb.memory", "write")
        if self._memory is None:
            raise RuntimeError("AgentKBLayer was built without a MemoryStore")
        sources = [{"label": s.label, "title": s.title, "url": s.url,
                    "version": context.page_versions.get(source_key(s.title, s.url))} for s in context.sources]
        return self._memory.record(name, user, question, result, sources)

    def recall(self, agent_cert: x509.Certificate, user: str, query: str, kind: str = "facts",
               top_k: int = 5) -> list[dict]:
        """kind: "facts" (semantic) or "episodes" (episodic). Hints for the agent, never citable sources."""
        name = self._agent(agent_cert, "kb.memory", "read")
        if self._memory is None:
            raise RuntimeError("AgentKBLayer was built without a MemoryStore")
        if kind == "facts":
            return self._memory.search_facts(name, user, query, top_k)
        if kind == "episodes":
            return self._memory.search_episodes(name, user, query, top_k)
        raise ValueError(f"kind must be 'facts' or 'episodes', got {kind!r}")
