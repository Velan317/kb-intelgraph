"""Hallucination controls around M8 (layers 1, 3 and 4 — see kb.generation).

A claim survives only if ALL of these hold, each checked independently:
  a. citation   — it cites at least one source that exists;
  b. anchors    — every literal it asserts (numbers, endpoints, topic/table
                  names, identifiers, ALL-CAPS terms) appears verbatim in the
                  cited source text. Deterministic: a fabricated number or
                  name fails here no matter how plausible it sounds;
  c. entailment — a separate judge call confirms the cited text states it.
A sentence that draws on two retrieved passages but cites one is not unsupported: a literal missing from
the cited passage may be verbatim in another passage about the subject, and the judge then reads both; that
passage's citation is added to the sentence. A literal in no retrieved passage still fails at (b).

Nothing here can make hallucination impossible — the judge is itself a
model — but an unsupported sentence has to defeat three independent checks
to reach the user, and every removal is disclosed, never silent.
"""
from __future__ import annotations

import contextvars
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from kb import generation, trace

JUDGES = 4  # sentences of one answer judged at the same time
EVIDENCE_GATE = 0.30  # min re-ranker relevance of the best passage to attempt an answer at all

_CITATION = re.compile(r"\[(S\d+)\]")
_DISCLAIMER = re.compile(
    r"\b(do(?:es)? not|don't|doesn't|not)\s+(?:explicitly\s+)?(specify|specified|mention|mentioned|cover|covered|state|stated|say|provide|provided|include|included)\b",
    re.I,
)
_ANCHOR_PATTERNS = [
    re.compile(r"`([^`]+)`"),  # anything the model put in backticks
    re.compile(r"(?<![\w/])/[\w{}\-]+(?:/[\w{}\-]+)+"),  # endpoints: /payment/refund/initiate
    re.compile(r"\b[A-Za-z]+(?:[-_][A-Za-z0-9]+)+\b"),  # kebab/snake names: payment-success-receipt, fare_quote_audit
    re.compile(r"\b[a-z]+[A-Z][A-Za-z0-9]*\b"),  # camelCase: createRefund
    re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b"),  # PascalCase compounds: PostgreSQL, ScyllaDB
    re.compile(r"\b[A-Z]{2,}[A-Z0-9_]*\b"),  # ALL-CAPS terms: OTP, AVAILABLE, TPL_RIDE_ARRIVING
    re.compile(r"\b\d+(?:\.\d+)?\b"),  # numbers
    re.compile(r"(?<=[a-z,;:)] )[A-Z][a-z]{2,}\b"),  # proper nouns mid-sentence: vendors/products (Twilio, Kafka, Redis)
]
_SPECULATION = re.compile(r"\b(but|however|although|likely|probably|typically|usually|generally|presumably|may be|might be|could be)\b", re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"(*-])|\n+")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


@dataclass
class ClaimCheck:
    text: str
    citations: list[str]
    anchors: list[str]
    missing_anchors: list[str] = field(default_factory=list)
    entailed: bool | None = None
    disclaimer: bool = False
    auto_cited: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def supported(self) -> bool:
        return not self.reasons


@dataclass
class GroundingResult:
    status: str  # answered | partial | refused
    answer: str
    claims: list[ClaimCheck]
    refusal_reason: str | None = None


def evidence_gate(best_relevance: float) -> bool:
    return best_relevance >= EVIDENCE_GATE


def split_claims(answer: str) -> list[str]:
    # citation placed after the full stop ("... ledger. [S1]") -> keep it with its sentence
    text = re.sub(r"([.!?])\s*((?:\[S\d+\])+)", r" \2\1", answer)
    parts = (_BULLET.sub("", p).strip() for p in _SENTENCE_SPLIT.split(text))
    return [p for p in parts if re.search(r"[A-Za-z]{3}", _CITATION.sub("", p))]


_TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")


def extract_anchors(claim: str) -> list[str]:
    body = _CITATION.sub(" ", claim)
    found = [f"{int(h)}:{m}" for h, m in _TIME.findall(body)]  # a clock time is one literal, checked in any of its forms
    body = _TIME.sub(" ", body)
    for pattern in _ANCHOR_PATTERNS:
        for m in pattern.finditer(body):
            token = (m.group(1) if m.groups() else m.group()).strip()
            if token and token not in found:
                found.append(token)
    return found


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("`", "").replace("**", "")).lower()


_JUDGE_PROMPT = """You are a strict fact-checker. Decide whether the CLAIM is fully stated by the SOURCE text.
- SUPPORTED: every part of the claim is explicitly stated in, or a direct restatement of, the source.
- NOT_SUPPORTED: any part is missing from the source, contradicts it, or needs outside knowledge or guessing.
Reply with exactly one word: SUPPORTED or NOT_SUPPORTED."""


def _entailed(claim: str, source_text: str) -> bool:
    trace.count("judge_calls")  # citation check: also counted in model_calls
    verdict = generation.chat(_JUDGE_PROMPT, f"SOURCE:\n{source_text}\n\nCLAIM:\n{_CITATION.sub('', claim).strip()}", max_tokens=5)
    return verdict.strip().upper().startswith("SUPPORTED")


# Used only when the request names a subject: the SAME single judge call also says whether the claim answers
# the request, so relevance costs no extra model call. A reply that lacks the second word counts as relevant
# (the cheap check, a cited source that is off-subject, does not depend on the model).
_JUDGE_RELEVANCE_PROMPT = _JUDGE_PROMPT.replace("Reply with exactly one word: SUPPORTED or NOT_SUPPORTED.", """Then decide whether the CLAIM helps answer the REQUEST about its subject.
- RELEVANT: it answers or directly informs the REQUEST, about the subject the request names.
- OFF_TOPIC: it is about something else (another product or system, or an unrelated topic), even if the source states it.
Reply with exactly two words: SUPPORTED or NOT_SUPPORTED, then RELEVANT or OFF_TOPIC.""")
NOT_ANSWER = "does not answer the request"


def _judge(claim: str, source_text: str, request: str) -> tuple[bool, bool]:
    """-> (supported, relevant) from one model call."""
    trace.count("judge_calls")  # citation check: also counted in model_calls
    verdict = generation.chat(_JUDGE_RELEVANCE_PROMPT, f"REQUEST:\n{request}\n\nSOURCE:\n{source_text}\n\nCLAIM:\n{_CITATION.sub('', claim).strip()}",
                              max_tokens=10).strip().upper()
    return verdict.startswith("SUPPORTED"), "OFF_TOPIC" not in verdict


def _has_word(literal: str, normalized_text: str) -> bool:  # whole words only: a made-up "5" is not excused by "15"
    return bool(re.search(rf"(?<!\w){re.escape(_normalize(literal))}(?!\w)", normalized_text))


def _stated(anchor: str, normalized: str) -> bool:
    """Is the literal in the (normalized) source text? A number must match as a whole number:
    a made-up "4" is not stated by a passage that says "45" or "240"."""
    a = _normalize(anchor)
    if t := _TIME.fullmatch(a):  # 7:00 = 07:00 = time(7, 0): the same time written as text or as code
        h, m = int(t[1]), int(t[2])
        return bool(re.search(rf"(?<![\d:])0?{h}:{m:02d}(?![\d:])|\btime\(\s*0?{h}\s*,\s*0?{m}\s*[,)]", normalized))
    if re.fullmatch(r"\d+(?:\.\d+)?", a):
        return re.search(rf"(?<![\d.]){re.escape(a)}(?!\d|\.\d)", normalized) is not None
    return a in normalized


def check_claim(claim: str, sources: dict[str, str], question: str = "", titles: dict[str, str] | None = None,
                subject: tuple[str, ...] | list[str] = (), off_subject: frozenset[str] | set[str] = frozenset()) -> ClaimCheck:
    """subject / off_subject: the request's subject words and the labels of sources not about it (kb.question);
    both empty = a request with no subject, checked exactly as before."""
    citations = list(dict.fromkeys(_CITATION.findall(claim)))
    # A literal the user's own question used ("LLD", "MR", "Docker") is a restatement, not a new
    # fact, so it need not appear verbatim in the source. The judge still checks the whole claim.
    asked = _normalize(question)
    anchors = [a for a in extract_anchors(claim) if not (asked and _has_word(a, asked))]
    check = ClaimCheck(text=claim, citations=citations, anchors=anchors)
    if not citations and _DISCLAIMER.search(claim) and not _SPECULATION.search(claim):
        # "The sources do not specify a WhatsApp vendor." asserts nothing — allowed.
        # Any hedge/contrast ("..., but it is likely Twilio") makes it a claim again.
        check.disclaimer = True
        return check
    valid = [c for c in citations if c in sources]
    if not valid:
        if citations:
            check.reasons.append(f"cites unknown source {citations}")
            return check
        return _auto_cite(check, {k: v for k, v in sources.items() if not (subject and k in off_subject)}, question, subject)
    if subject and all(c in off_subject for c in valid):  # supported or not, it is about something else
        check.reasons.append(f"{NOT_ANSWER}: its source is not about {' '.join(subject)}")
        return check
    cited_text = "\n\n".join(sources[c] for c in valid)
    normalized = _normalize(cited_text)
    # The answering model is shown each passage under its page title (generation.format_sources), and a
    # passage often leaves the page's subject unnamed ("the queue"). A NAME taken from the cited page's own
    # title is therefore that source's wording, not an invention. Numbers never get this: passage only.
    headed = _normalize(" ".join((titles or {}).get(c, "") for c in valid))
    check.missing_anchors = [a for a in anchors if not _stated(a, normalized)
                             and not (re.search(r"[A-Za-z]", a) and _has_word(a, headed))]
    others = {k: _normalize(v) for k, v in sources.items() if k not in valid and not (subject and k in off_subject)}
    if check.missing_anchors:
        # A sentence that draws on two passages but cites one ("480 seconds, which is 8 minutes [S1]", the 8 being in S3):
        # each missing literal must be verbatim in another passage about the subject, and the judge then reads both.
        extra = [next((k for k, t in others.items() if _stated(a, t)), None) for a in check.missing_anchors]
        if None in extra:
            # Already unsupported: a judge call could not change the outcome, only cost tokens.
            check.reasons.append(f"not in cited source: {', '.join(check.missing_anchors)}")
            return check
        valid, check.missing_anchors = valid + list(dict.fromkeys(extra)), []

    def judged(labels: list[str]) -> tuple[bool, bool]:  # the judge reads what the answering model read
        shown = "\n\n".join(f"(from: {titles[c]})\n{sources[c]}" if titles and titles.get(c) else sources[c] for c in labels)
        return _judge(claim, shown, question) if subject else (_entailed(claim, shown), True)
    check.entailed, relevant = judged(valid)
    if not check.entailed and not set(valid) & set(others) and others:
        # Same case with no literal to go by: one more call, with the uncited passage that shares most words with the sentence.
        said = set(re.findall(r"[a-z0-9]{3,}", _normalize(claim)))
        best = max(others, key=lambda k: len(said & set(re.findall(r"[a-z0-9]{3,}", others[k]))))
        check.entailed, relevant = judged(valid + [best])
        valid = valid + [best] if check.entailed else valid
    if added := [c for c in valid if c not in citations]:  # the citation the sentence should have carried
        check.citations = valid
        check.text = f"{check.text.rstrip(' .')}{''.join(f'[{c}]' for c in added)}."
    if not check.entailed:
        check.reasons.append("judge: cited source does not state this")
    elif not relevant:
        check.reasons.append(f"{NOT_ANSWER}: it is about something other than {' '.join(subject)}")
    return check


def _auto_cite(check: ClaimCheck, sources: dict[str, str], question: str = "", subject=()) -> ClaimCheck:
    """The model forgot a citation. Rescue the sentence only if one source passes
    the SAME bar a cited sentence must: every literal verbatim in it, and the judge
    confirms it states the claim and, when the request names a subject, that the claim answers it (the same
    one call as for a cited sentence). Needs >=1 anchor so a vague sentence can't attach
    to whatever source a lenient judge happens to accept. Hedged or disclaimer-
    shaped sentences ("not specified, but likely Twilio") are never rescued: a
    guess that happens to name something in the sources is still a guess."""
    if _SPECULATION.search(check.text) or _DISCLAIMER.search(check.text):
        check.reasons.append("uncited speculation")
        return check
    if check.anchors:
        for label, text in sources.items():
            normalized = _normalize(text)
            if not all(_stated(a, normalized) for a in check.anchors):
                continue
            ok, relevant = _judge(check.text, text, question) if subject else (_entailed(check.text, text), True)
            if ok and not relevant:  # true, but about something else: not rescued
                check.reasons.append(f"{NOT_ANSWER}: it is about something other than {' '.join(subject)}")
                return check
            if ok:
                check.citations, check.entailed = [label], True
                check.text = f"{check.text.rstrip(' .')} [{label}]."
                check.auto_cited = True
                return check
    check.reasons.append("no valid citation")
    return check


def verify(answer: str, sources: dict[str, str], question: str = "", titles: dict[str, str] | None = None,
           subject=(), off_subject=frozenset()) -> list[ClaimCheck]:
    claims = split_claims(answer)
    with ThreadPoolExecutor(max_workers=min(JUDGES, len(claims)) or 1) as pool:  # each sentence's judge call is independent; order is kept
        # each call in a copy of this request's context, so its judge calls count in the request's trace
        jobs = [pool.submit(contextvars.copy_context().run, check_claim, c, sources, question, titles, subject, off_subject) for c in claims]
        return [j.result() for j in jobs]


def enforce(answer: str, sources: dict[str, str], question: str = "", titles: dict[str, str] | None = None,
            subject=(), off_subject=frozenset()) -> GroundingResult:
    """titles: {label: page title} exactly as the answering model was shown them; optional."""
    if answer.strip().startswith(generation.REFUSAL) or not answer.strip():
        return GroundingResult("refused", "", [], "model: sources do not contain the answer")
    claims = verify(answer, sources, question, titles, subject, off_subject)
    kept = [c for c in claims if c.supported]
    if not any(not c.disclaimer for c in kept):
        if any(NOT_ANSWER in r for c in claims for r in c.reasons):
            return GroundingResult("refused", "", claims, f"the sources did not cover the request: what they state is not about {' '.join(subject)}")
        return GroundingResult("refused", "", claims, "no claim survived verification")
    status = "answered" if len(kept) == len(claims) else "partial"
    return GroundingResult(status, " ".join(c.text for c in kept), claims)
