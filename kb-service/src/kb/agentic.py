"""Agentic search: a capped retry loop around AgentKBLayer.read.

    pass 1   layer.read(question)                 enough evidence -> returned unchanged, no extra cost
    pass 2-3 only when pass 1 was refused for thin evidence: the LLM proposes other search words
             (given the question and the page titles already seen) and the layer reads again

The rewrite reaches the page fetch and nothing else (read(search_query=...)): naming, ranking, the
evidence gate and the answer guard judge the request as the user wrote it, so a rewrite can bring
different pages but cannot make a weak passage look strong. Evidence found on a retry must also clear
RETRY_GATE, a higher bar than the first read's gate. Never retried: an access denial (raised
before any fetch), a refusal on a read where the scans withheld any page or attached file (a lab upload
the intake refused was "answered" from an unrelated page by a retry), and a refusal because the setting
the request names is on no cleared passage: the keyword search already looked for that exact name, every
rewrite repeated it, and on the development set those retries (6 of 7) cost ~8k tokens each and found nothing.

KB_AGENTIC_PASSES: extra passes allowed, default 2, 0 = off, never more than MAX_EXTRA.
Every pass is in the audit log (the layer's kb_layer_read event carries the search query) and one
kb_agentic event closes the loop.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Callable

from kb import generation
from kb.agent_kb_layer import AgentKBLayer, KBContext
from kb.question import Analysis

log = logging.getLogger(__name__)
MAX_EXTRA = 2
# A retry is a second draw at the evidence gate, so it has to clear a higher bar than the first read.
# At the gate's own 0.30 a retry turned a refused trap question into an answer (best passage 0.35,
# "same topic, answer not there") and a correct refusal into wrong-page evidence (0.54), on the
# development set; right answers there score 0.9+.
# ponytail: one fixed bar tuned on 50 questions with one re-ranker; re-tune if the re-ranker changes.
RETRY_GATE = 0.70
QUERY_CHARS = 200
SYSTEM = (
    "You help search an engineering wiki. A search for the question below found no page that answers it. "
    "Reply with ONE line: a different search query of at most 12 words, using other words a wiki page that "
    "answers it would use (the likely page title, product or component names, synonyms). "
    "Do not repeat an earlier query. Do not answer the question. No quotes, no explanation."
)


def extra_passes() -> int:
    return max(0, min(MAX_EXTRA, int(os.environ.get("KB_AGENTIC_PASSES", str(MAX_EXTRA)))))


def _rewrite(chat: Callable[..., str], question: str, seen: list[str], tried: list[str]) -> str:
    user = (f"QUESTION: {question}\n\nPAGES ALREADY SEEN (none answers it):\n" + "\n".join(f"- {t}" for t in seen[:30])
            + "\n\nEARLIER QUERIES:\n" + "\n".join(f"- {q}" for q in tried))
    lines = chat(SYSTEM, user, max_tokens=40).strip().splitlines()
    return lines[0].strip(" \"'`")[:QUERY_CHARS] if lines else ""


SEARCHES = 3  # model-written searches per request (before the first read, not only on a retry)
SEARCH_TIMEOUT = 20  # seconds; slower = no extra searches, the request goes on as without a model
SEARCH_SYSTEM = (
    "You help search an engineering wiki, its tickets and its code. Reply with up to 3 lines, each a different short keyword "
    "search (2 to 6 words) for the request below, using other words a page, ticket or code about it would use (synonyms, "
    "the likely page title, component names). Keep any product or system the request names. "
    "Do not answer the request. No numbering, no quotes, no explanation."
)


def _searches(chat: Callable[..., str], question: str) -> list[str]:
    lines = chat(SEARCH_SYSTEM, f"REQUEST: {question}", max_tokens=60).strip().splitlines()
    out = [ln.strip(" -*•\t\"'`").lstrip("0123456789.) ").strip()[:QUERY_CHARS] for ln in lines]
    return [q for q in dict.fromkeys(out) if q and q.lower() != question.strip().lower()][:SEARCHES]


def searches(chat: Callable[..., str] | None = None):
    """The fetch's rewrite (kb.intelgraph_fetch.graph_first): one model call turns the request into up to SEARCHES keyword
    searches, run against the live search beside the request itself. No KB_LLM (checked per request), a model error or a
    timeout: [] and the fetch is exactly what it was without a model."""
    async def rewrite(question: str) -> list[str]:
        if chat is None and not os.environ.get("KB_LLM"):
            return []
        try:
            return await asyncio.wait_for(asyncio.to_thread(_searches, chat or generation.chat, question), SEARCH_TIMEOUT)
        except Exception as exc:  # TimeoutError included: the thread may still finish; its answer is dropped
            log.warning("model-written searches unavailable (%s): searching with the request alone", type(exc).__name__)
            return []
    return rewrite


async def read(layer: AgentKBLayer, agent_cert, user: str, question: str, previous: str | None = None,
               files: list[tuple[str, bytes]] = (), chat: Callable[..., str] = generation.chat) -> tuple[KBContext, list[dict]]:
    """-> (context, passes). passes: one {"query", "status", "reason"} per read, the first with the
    request itself. If no pass finds evidence the first refusal is returned."""
    first = ctx = await layer.read(agent_cert, user, question, previous=previous, files=files)
    passes = [{"query": question, "status": ctx.status, "reason": ctx.refusal_reason}]
    seen, tried = list(ctx.seen), [question]
    known = Analysis(" ".join(ctx.subject_terms) or None, ctx.topic, ctx.kind, tuple(ctx.subject_terms))  # asked of the model once, not per pass
    for _ in range(extra_passes()):
        # A development or locating request whose subject the graph already answered wants the lists, not another page.
        if not ctx.thin_evidence or (ctx.kind in ("dev_request", "locate") and ctx.graph_hit):
            break
        query = await asyncio.to_thread(_rewrite, chat, question, seen, tried)
        if not query or query.lower() in (q.lower() for q in tried):
            break  # nothing new to search for
        ctx = await layer.read(agent_cert, user, question, previous=previous, files=files, search_query=query, analysis=known)
        best = max((s.relevance or 0.0 for s in ctx.sources), default=0.0)
        if ctx.status == "ok" and best < RETRY_GATE:
            passes.append({"query": query, "status": "refused", "reason": f"retry bar: best passage relevance {best:.2f} < {RETRY_GATE}"})
            ctx = first  # still thin: keep looking, and fall back to the first refusal
        else:
            passes.append({"query": query, "status": ctx.status, "reason": ctx.refusal_reason})
        tried.append(query)
        seen += [t for t in ctx.seen if t not in seen]
    if len(passes) > 1:
        layer._audit.append({"event": "kb_agentic", "agent": first.agent, "passes": len(passes),
                             "queries": tried[1:], "outcomes": [p["status"] for p in passes], "status": ctx.status})
    return (ctx if ctx.status == "ok" else first), passes
