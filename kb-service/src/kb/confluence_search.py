"""Turning a request into Confluence searches and picking which pages to fetch.

Pure functions: no MCP SDK, so the agent layer and tests use them directly.
The live connector (confluence_connector.py) supplies `search` and `get_body`.

Request -> terms -> three CQL passes (strict, title, loose), all three always run.
Candidates from every pass are merged and ranked: most request terms in the
page title first, then the stricter pass, then Confluence's own order. So a
page the request names is never crowded out by pages that merely mention
the words (found by the external lab review, gaps 1-3).
"""
from __future__ import annotations

import re
from typing import Awaitable, Callable

MAX_TERMS = 10

# Plain English filler plus the request boilerplate agents send ("create the HLD
# from the existing design page"): these name the deliverable, not the topic.
_STOPWORDS = set(
    "a an the and or of to in on for with without by from as at is are be been must should shall will would can could "
    "may might system user users when then that this these those it its into via per each any all not no only also "
    "has have had do does using use used so such than which who what where how keep handle ensure support provide "
    "allow able need needs needed required requirement service services happens happen long kept after many much there "
    "their they we our us you your me my i if up please now want wants like let lets make write create creat build "
    "add new module modules sub-module submodule fix fixes design designs hld lld epic epics story stories page pages "
    "existing based generate detailed functional test tests case cases document doc runbook "
    "about described describes team reviewed review last week yesterday today recently".split()
)
# "As a platform engineer I want ..." - the role names who asks, not the topic.
_STORY_ROLE = re.compile(r"\bas an? [\w -]{1,40}?,? i (?:want|need|would like)\b", re.I
)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}|\b[A-Z]{2}\b|\b\d{3,}\b")  # words, 2-letter abbreviations (HA, DB), codes (429)


def requirement_to_terms(requirement: str, max_terms: int = MAX_TERMS) -> list[str]:
    terms: list[str] = []
    for w in _WORD.findall(_STORY_ROLE.sub(" ", requirement)):
        lw = w.lower()
        if lw not in _STOPWORDS and lw not in terms:
            terms.append(lw)
    return terms[:max_terms] or ["documentation"]


def requirement_to_cql(terms: list[str]) -> dict[str, str]:
    """strict: every term in the text; title: any term in the title; loose: any term anywhere."""
    any_of = lambda field: " OR ".join(f'{field} ~ "{t}"' for t in terms)  # noqa: E731
    return {
        "strict": f'type = page AND text ~ "{" ".join(terms)}"',
        "title": f"type = page AND ({any_of('title')})",
        "loose": f"type = page AND ({any_of('text')})",
    }


def _norm(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word  # "cronjobs" ~ "cronjob"


def title_words(title: str) -> set[str]:
    """Title words, with CamelCase names also split: "PatroniLongRunningTransactionDetected"
    carries patroni/long/running/..., "ScheduledJobs" carries scheduled/jobs."""
    camel = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", title)
    return {_norm(w) for w in re.findall(r"[a-z0-9]+", title.lower()) + [c.lower() for c in camel]}


def title_hits(terms: list[str], title: str) -> int:
    """How many request terms the title carries (a hyphenated term needs all its parts)."""
    words = title_words(title)
    return sum(all(_norm(p) in words for p in re.findall(r"[a-z0-9]+", t)) for t in terms)


_FILLER = {"a", "an", "the", "of", "and", "or", "for", "to", "in", "on", "with", "by"}  # every other title word must be said
# "... from the existing HA page", "using our gRPC guidance": the request names its source.
_NAMED = re.compile(r"\b(?:from|using|in|on|of|per)\s+(?:the|our|this)\s+(?:existing\s+)?((?:[\w.:-]+\s+){1,6}?)"
                    r"(?:page|guide|guidance|guideline|runbook|design|notes|checklist|document|doc|lld|hld)s?\b", re.I)


def named_titles(request: str, titles: list[str]) -> list[str]:
    """Titles the request names. A title written out in full in the request wins
    ("Bound service account tokens: ..."); otherwise a phrase like "from the HA page"
    names every title holding 3/4 of its words. Full titles first, or "from the alert
    runbook" would pick every "... Alerts" page over PatroniLongRunningTransactionDetected."""
    said = set(re.findall(r"[a-z0-9]+", request.lower()))
    words = {t: set(re.findall(r"[a-z0-9]+", t.lower())) - _FILLER for t in titles}
    said_in_full = [t for t in titles if words[t] and words[t] <= said]
    # A short, generic title ("Semantic Search", "Kustomize", "HTTP Router") turns up inside ordinary
    # questions; taken as "named" it replaced every other candidate with that page. So only titles of
    # 3+ words, or one that is an identifier (PatroniLongRunningTransactionDetected), are named by being
    # said in full; a short one is named by a phrase ("from the X page") below.
    specific = lambda t: len(words[t]) >= 3 or re.search(r"[a-z][A-Z]|_|\d", t)
    full = [t for t in said_in_full if specific(t)]
    # "the HTTP Router on-call guide": the longer title that adds most of the request's other words is the
    # page it means, even though the short title it extends is not named itself.
    full += [t for t in titles if t not in full and any(words[f] < words[t] for f in said_in_full)
             and len(words[t] & said) / len(words[t]) >= 0.75]
    if full:
        return full
    out = []
    for phrase in _NAMED.findall(request):
        terms = [t for t in requirement_to_terms(phrase) if t != "documentation"]
        out += [t for t in titles if terms and title_hits(terms, t) / len(terms) >= 0.75 and t not in out]
    return out


def quotes(request: str, body: str, n: int = 5) -> bool:
    """The page contains n consecutive words of the request, three of them topic words:
    the request quotes it (a figure caption, a heading), whatever the page is titled."""
    words = re.findall(r"[a-z0-9]+", request.lower())
    text = " " + " ".join(re.findall(r"[a-z0-9]+", body.lower())) + " "
    for i in range(len(words) - n + 1):
        window = words[i:i + n]
        if sum(w not in _STOPWORDS for w in window) >= 3 and f" {' '.join(window)} " in text:
            return True
    return False


Search = Callable[[str, int], Awaitable[dict]]  # cql, limit -> searchConfluence payload
GetBody = Callable[[dict], Awaitable[dict]]  # search hit -> page dict with "body"


CANDIDATES = 3  # search results considered per pass, as a multiple of max_pages (titles only, no bodies)


async def collect_pages(requirement: str, max_pages: int, search: Search, get_body: GetBody) -> dict:
    terms = requirement_to_terms(requirement)
    passes = requirement_to_cql(terms)
    best: dict[str, tuple] = {}
    counts = {}
    for p_idx, (label, cql) in enumerate(passes.items()):
        hits = (await search(cql, max_pages * CANDIDATES))["data"]
        counts[label] = hits.get("totalSize", 0)
        for rank, h in enumerate(hits["results"]):
            pid = h["content"]["id"]
            hits_ = title_hits(terms, h["content"]["title"])
            if rank >= max_pages and (hits_ < 2 or hits_ / len(terms) < 0.25):
                # ponytail: fixed bar tuned on the lab corpus; beyond the usual budget only a
                # strong title match earns a slot, or two shared words ("http", "call") crowd out the page
                continue
            key = (-hits_ if hits_ >= 2 else 0, p_idx, rank)  # one shared title word must not beat a page matching every term
            if pid not in best or key < best[pid][0]:
                best[pid] = (key, h | {"_match": label})
    chosen = [h for _, h in sorted(best.values(), key=lambda kv: kv[0])[:max_pages]]
    pages = [await get_body(h) for h in chosen]
    return {"cql": passes, "terms": terms, "hit_counts": counts, "pages": pages}


def demo() -> None:
    assert requirement_to_terms("Build a new HA module for the CI DB. Fix our API returning 429.") == ["ha", "ci", "db", "api", "returning", "429"]
    assert title_hits(["cronjobs", "service-to-service"], "CronJob v2: Service to Service Auth") == 2
    assert title_hits(["patroni", "transaction", "alert"], "PatroniLongRunningTransactionDetected") == 2
    assert requirement_to_terms("As a platform engineer I want retries with backoff") == ["retries", "backoff"]
    titles = ["PostgreSQL HA", "CI Runners", "Application resiliency patterns", "Implementing the Circuit Breaker pattern"]
    assert named_titles("Build a new HA module for the CI DB. Create the HLD from the existing HA page.", titles) == ["PostgreSQL HA"]
    assert named_titles("Retry module: create the HLD from the application resiliency patterns page.", titles) == [titles[2]]
    assert named_titles("Create the fix design from the runbook.", titles) == []
    assert named_titles("PatroniLongRunningTransactionDetected fix: from the alert runbook.",
                        ["PatroniLongRunningTransactionDetected", "Traffic Cessation Alerts"]) == ["PatroniLongRunningTransactionDetected"]
    assert quotes("eShopOnContainers reference application development architecture figure: test cases",
                  "![eShopOnContainers reference application development architecture.](./media/a.png)")
    assert not quotes("generate functional test cases for the design", "generate functional test cases for the design")
    print("confluence_search demo OK")


if __name__ == "__main__":
    demo()
