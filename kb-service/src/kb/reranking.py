"""M7 re-ranking: a cross-encoder re-scores retrieval's shortlist.

Retrieval (BM25 + vectors) is fast but scores query and chunk separately;
a cross-encoder reads the query and each candidate chunk *together*, which
is much better at "does this passage actually answer this?" — but too slow
to run over the whole index. So: retrieve a wide shortlist, re-rank it,
keep the top_k.

The score this returns is an absolute relevance (sigmoid of the model's
logit, 0-1), unlike retrieval's per-query min-max-normalised score, where
the top hit always looks like ~0.9 however poor the match is.
"""
from __future__ import annotations

import logging
import math
import os

from kb import local_models, trace


def rerank(
    query: str,
    candidates: list[tuple[str, float, dict]],
    text_by_id: dict[str, str],
    top_k: int,
    subject: str | None = None,
    topic: str = "",
) -> list[tuple[str, float, dict]]:
    """Returns (chunk_id, relevance 0-1, payload + retrieval_rank/retrieval_score)."""
    scored = [(cid, s, p) for cid, s, p in candidates if cid in text_by_id]
    if not scored:
        return []
    texts = [text_by_id[cid] for cid, _, _ in scored]
    relevance = None
    mode = os.environ.get("KB_RERANKER", "")
    if mode.startswith("llm:"):  # hosted LLM scores the shortlist (kb.llm_rerank); local model if it fails
        from kb import llm_rerank
        trace.count("model_calls")
        try:
            # subject/topic only when the request has one: scores() stays callable as before otherwise
            with trace.stage("llm_rerank"):  # a failure is marked on this stage (its error type), then the local model takes over
                relevance = llm_rerank.scores(mode[4:], query, texts, **({"subject": subject, "topic": topic} if subject else {}))
        except Exception as exc:
            trace.count("model_failures")
            logging.getLogger(__name__).warning("LLM re-rank failed, using the local cross-encoder: %s", type(exc).__name__)
    local = [1 / (1 + math.exp(-logit)) for logit in local_models.cross_encode(query, texts)]
    # The LLM scores in whole steps (many passages tie at 6/10 or 10/10 on broad requests, and ties fell
    # to an arbitrary order); the local cross-encoder orders passages inside a step, never across one.
    # That 0.1 share can lift a passage the LLM scored 3/10 (0.27) over the 0.30 evidence gate, and it has to:
    # cut to 0.02 it refused two answerable development questions whose answer passage the LLM had scored 3
    # while the local model scored it ~1.0 (held-out 3 D28, lab N11), for one trap question refused.
    relevance = local if relevance is None else [0.9 * r + 0.1 * c for r, c in zip(relevance, local)]
    reranked = [
        (cid, rel, {**payload, "retrieval_rank": rank, "retrieval_score": round(score, 4)})
        for rank, ((cid, score, payload), rel) in enumerate(zip(scored, relevance), start=1)
    ]
    reranked.sort(key=lambda r: (-r[1], r[0]))  # chunk_id tiebreak: deterministic order, same as retrieve()
    return reranked[:top_k]


def local_rank(query: str, candidates: list, text_by_id: dict, top_k: int, **_) -> list:
    """rerank with the local cross-encoder alone (never the hosted model); same result shape."""
    scored = [c for c in candidates if c[0] in text_by_id]
    rel = [1 / (1 + math.exp(-x)) for x in local_models.cross_encode(query, [text_by_id[c[0]] for c in scored])] if scored else []
    out = [(cid, r, {**p, "retrieval_rank": n, "retrieval_score": round(s, 4)}) for n, ((cid, s, p), r) in enumerate(zip(scored, rel), 1)]
    return sorted(out, key=lambda x: (-x[1], x[0]))[:top_k]
