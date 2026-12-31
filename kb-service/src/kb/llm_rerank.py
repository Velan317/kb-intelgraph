"""Re-ranking with a hosted LLM (Databricks Model Serving) instead of the local cross-encoder.

The local MiniLM cross-encoder was the measured bottleneck: on the development set the right page was
fetched for 37/40 questions and its passages were shortlisted, but MiniLM ranked the answering passage
below look-alikes. One LLM call scores the whole shortlist (listwise, temperature 0): 10 = the passage
states the answer, 0 = unrelated. Scores become 0-1 relevance, so the evidence gate (0.30) still applies.

On by KB_RERANKER=llm:<serving endpoint>; auth is the Databricks SDK default (app service principal on
Apps, DATABRICKS_CONFIG_PROFILE locally). Content goes to a model inside the client's own workspace
(data residency); which endpoint is approved is a separate decision. Any failure falls back to the local cross-encoder.
"""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache

log = logging.getLogger(__name__)
PASSAGE_CHARS = 1200  # per passage in the prompt: bounds tokens (~30 passages -> ~9k tokens)
SYSTEM = (
    "You judge whether passages answer a question. Score every passage from 0 to 10: "
    "10 = it states the specific answer; 6 = it states most of it; 3 = same topic, but the specific answer is not there; "
    "0 = unrelated. Judge only what the passage says, not what you know. "
    'Reply with JSON only, one entry per passage number: {"0": <score>, "1": <score>, ...}'
)
# When the request names a subject the score is "does this passage help with THIS request about THIS subject".
# The first version gave 10/10 to six passages of an unrelated product that used the request's words.
SYSTEM_SUBJECT = (
    "You judge whether passages help answer a request about a specific subject. Score every passage from 0 to 10 for: "
    "does this passage help answer THIS request about THIS subject? "
    "10 = it states the specific answer, about that subject; 6 = it states most of it, about that subject; "
    "3 = it is about that subject but the specific answer is not there; "
    "1 = it uses the same words or topic but is about a different product, system or subject; 0 = unrelated. "
    "A passage about another product scores 1 at most, however often it repeats the request's words. "
    "Use the whole range: passages that help differently get different scores. Judge only what the passage says, not what you know. "
    'Reply with JSON only, one entry per passage number: {"0": <score>, "1": <score>, ...}'
)


@lru_cache(maxsize=1)
def _client():
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient()


def scores(endpoint: str, question: str, passages: list[str], subject: str | None = None, topic: str = "") -> list[float]:
    """0-1 relevance per passage, in order. Raises on a malformed reply (caller falls back)."""
    from databricks.sdk.service.serving import ChatMessage, ChatMessageRole
    body = "\n\n".join(f"[{i}] {p[:PASSAGE_CHARS]}" for i, p in enumerate(passages))
    head = f"QUESTION: {question}" + (f"\nSUBJECT: {subject}\nTOPIC: {topic}" if subject else "")
    r = _client().serving_endpoints.query(
        name=endpoint, temperature=0, max_tokens=40 + 10 * len(passages),
        messages=[ChatMessage(role=ChatMessageRole.SYSTEM, content=SYSTEM_SUBJECT if subject else SYSTEM),
                  ChatMessage(role=ChatMessageRole.USER, content=f"{head}\n\nPASSAGES:\n{body}")])
    from kb.generation import USAGE  # one token total for re-ranking and answering
    if r.usage:
        USAGE["prompt"] += r.usage.prompt_tokens or 0
        USAGE["out"] += r.usage.completion_tokens or 0
    USAGE["calls"] += 1
    text = r.choices[0].message.content or ""
    found = re.search(r"\{.*\}", text, re.S)
    if not found:
        raise ValueError("no JSON in reply")  # never the reply itself: it may quote the passages
    got = {str(k).strip("[] "): v for k, v in json.loads(found.group(0)).items()}
    if not got:
        raise ValueError("empty scores")
    missing = len(passages) - sum(str(i) in got for i in range(len(passages)))
    if missing:
        log.warning("LLM re-rank scored %d of %d passages; %d unscored count as 0", len(passages) - missing, len(passages), missing)
    # A passage the model skipped scores 0: it can only lose rank, never be made to look supported.
    return [max(0.0, min(10.0, float(got.get(str(i), 0)))) / 10 for i in range(len(passages))]
