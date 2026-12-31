"""What is this request ABOUT? One cheap analysis, rules first, a model only to refine.

    analyse("i want to add a upload feature my intake agent")
      -> subject "intake agent", topic "upload feature", kind "dev_request"

subject: the product / system / component / agent the request concerns, or None when it names none (most
         documentation questions on a single-product knowledge base). Evidence must be about it, see on_subject.
kind:    doc_question | dev_request | locate | vague
The rules run with no model and never raise. With KB_LLM set and a chat callable, ONE short call may refine the
result; any failure or malformed reply silently keeps the rules' answer (only the exception type is logged).
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Callable

from kb.confluence_search import _STOPWORDS

log = logging.getLogger(__name__)
KINDS = ("doc_question", "dev_request", "locate", "vague")
_VERBS = ("add|build|implement|create|change|modify|update|extend|support|enable|introduce|develop|integrate|fix|remove|"
          "refactor|make|write|improve|rename|migrate|replace|delete|expose")
_W = r"[a-z0-9_-]+"
_DEV = re.compile(
    rf"\b(?:i|we)\s+(?:want|wanna|need|would like|plan|am trying|are trying|have)\s+(?:to\s+)?(?:{_VERBS})\b"  # "to" may be missing
    rf"|\b(?:i|we)\s+(?:want|wanna|need|would like)\s+(?:to\s+)?(?:let|allow|enable|help)\b"
    rf"|\b(?:i|we)\s+(?:want|need)\s+(?:a|an|the)?\s*(?:{_W}\s+)?{_W}\s+(?:feature|support|option|endpoint|button|screen)\b"
    rf"|^\s*(?:please\s+|can you\s+|could you\s+|let'?s\s+)?(?:{_VERBS})\b"
    rf"|\bhow\s+(?:do|can|could|should|would|to)\s*(?:i|we)?\s*(?:{_VERBS})\b", re.I)
_LOCATE = re.compile(
    r"\bwhere\b.{0,60}\b(?:handled|implemented|defined|configured|coded|located|declared|registered|wired|done|enforced|performed|checked)\b"
    r"|\b(?:which|what)\s+(?:file|files|module|class|function|package|code)\s+(?:handles?|implements?|contains?|defines?|is responsible|does)\b"
    r"|\bfind (?:the )?(?:code|file|implementation)\b|\bwho (?:owns|wrote|maintains)\b", re.I)
_VAGUE = re.compile(r"^\s*(?:tell me|talk|say something|info|information|details|overview|anything|something|explain|what about|about)\b", re.I)
# "my / our X": the system is the user's own. Lazy 1-4 words, ended by punctuation, the end, or a connective.
_POSS = re.compile(rf"\b(?:my|our)\s+((?:{_W}\s+){{0,3}}?{_W})(?=\s*(?:[,.?!;:]|$)|\s+(?:so|that|which|where|how|when|because|and|is|are|"
                   rf"does|do|can|should|will|for|to|in|on|with|handles?|supports?)\b)")
# "in/to/for/of the X agent|service|...": a name only when the request is about the user's own system.
_TYPED = re.compile(rf"\b(?:in|to|for|of|on|from|into|inside|within|about|with|does|do|is)\s+(?:the|this)\s+((?:{_W}\s+){{1,2}}"
                    r"(?:agent|service|app|application|system|module|component|api|portal|pipeline|bot|tool|platform|repo|repository|"
                    r"library|server|backend|frontend|engine|supervisor|plugin|dashboard|console|gateway|worker))\b")
# "... to|in|for <name>" at the very end of a development or locating request: "add a file upload api to orbit notify".
_TAIL = re.compile(rf"\b(?:to|in|into|for|of|on)\s+((?:{_W}\s+){{0,2}}{_W})\s*[.?!]*$")
_APOS = re.compile(rf"\b({_W}(?:\s{_W})?)'s\s+")
# "(subject: orbit-notify)": appended by the console when a person picks one of the choices offered for a vague request.
_PICKED = re.compile(r"\s*\(subject:\s*([^()]{1,60}?)\s*\)\s*$", re.I)
# A name in double quotes, two to four words: the person named the system ('retry policy for "orbit notify"').
_QUOTED = re.compile(rf'["\u201c]\s*({_W}(?:\s+{_W}){{1,3}})\s*["\u201d]')
_GENERIC_TAIL = {"production", "prod", "code", "it", "them", "this", "that", "place", "general", "order", "case", "time", "use", "practice", "files", "file"}
# Words that name no topic: a request left with only these ("fix it", "add a feature", "it doesnt work") is too broad to act on.
_EMPTY = {"feature", "features", "work", "works", "working", "doesnt", "doesn't", "broken", "better", "help", "thing", "things", "stuff", "problem",
          "issue", "bug", "fail", "fails", "failing", "wrong", "error", "something", "anything", "everything", "again", "now", "up", "out"}
# How people point at their own system without naming it: "for my existing code base", "in our app".
_OWN = {"existing", "current", "own", "whole", "entire", "code", "codebase", "base", "project", "repo", "repository", "app", "application",
        "system", "platform", "tool", "solution"}

_NOT_NAMES = {"what", "that", "it", "there", "here", "who", "let", "he", "she", "how", "where", "when", "this", "which"}
_FILLER = {"a", "an", "the", "my", "our", "this", "that", "of", "in", "to", "for", "on", "i", "we"}
_LEAD = re.compile(rf"\b(?:i|we)\s+(?:want|wanna|need|would like|plan|am trying|are trying|have)\s+(?:to\s+)?|\bhow\s+(?:do(?:es)?|can|could|should|would|to)\s*(?:i|we)?\s*"
                   rf"|\b(?:file|files|module|class|function|package|code)\s+(?:handles?|implements?|contains?|defines?|is responsible for|does)\b"
                   rf"|\b(?:handled|implemented|defined|configured|coded|located|declared|registered|wired|done|enforced|performed|checked)\b"
                   rf"|\b(?:{_VERBS})\b|\b(?:where|which|what|find|tell me|about)\b", re.I)


@dataclass(frozen=True)
class Analysis:
    subject: str | None = None
    topic: str = ""
    kind: str = "doc_question"
    subject_terms: tuple[str, ...] = ()


def _terms(subject: str | None) -> tuple[str, ...]:
    words = re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", subject or "").lower())
    return tuple(w for w in words if w not in _FILLER)


def _tail(text: str):
    """The name closing the request, when it is not a generic word ("to production", "in code"): "add X to orbit notify"."""
    m = _TAIL.search(text)
    words = m.group(1).split() if m else []
    ok = words and all(w[0].isalpha() for w in words) and not set(words) <= (_NOT_NAMES | _FILLER | _STOPWORDS | _GENERIC_TAIL | _EMPTY) \
        and not re.fullmatch(_VERBS, words[0])  # "i want to add a feature": "to add a feature" is the request, not a name
    return m if ok and len(text.split()) > len(words) + 2 else None


def no_topic(topic: str) -> bool:
    """Nothing but words that name no topic ("fix it", "add a feature", "it doesnt work"): there is nothing to answer, only to ask about."""
    return not [w for w in topic.split() if w not in _EMPTY]


def _rules(question: str) -> Analysis:
    picked = _PICKED.search(question)
    text = " ".join(_PICKED.sub("", question).lower().split())
    kind = "dev_request" if _DEV.search(text) else "locate" if _LOCATE.search(text) else "doc_question"
    # A subject is claimed only for a request that is about the user's own system (development or locating). On a
    # documentation question "our Harbor registry", "the kubelet's setting" or "my branch" is how people talk about
    # a topic, and demanding it on the page turned answerable questions into refusals; the model may still name one.
    found = _QUOTED.search(text)
    if not found and kind != "doc_question":
        found = _POSS.search(text) or _TYPED.search(text) or next(
            (m for m in _APOS.finditer(text) if m.group(1).split()[-1] not in _NOT_NAMES), None) or _tail(text)
    subject = " ".join(_terms(picked.group(1) if picked else found.group(1))) if picked or found else None
    if subject and not picked and set(subject.split()) <= _OWN:
        subject = None
    rest = text.replace(found.group(0), " ") if found else text
    topic = " ".join(w for w in re.findall(r"[a-z0-9_-]+", _LEAD.sub(" ", rest)) if w not in _STOPWORDS and w not in _FILLER)
    if not subject and kind == "doc_question" and _VAGUE.search(text) and len(topic.split()) <= 2:
        kind = "vague"
    if not subject and kind != "locate" and no_topic(topic):
        kind = "vague"
    return Analysis(subject or None, topic, kind, _terms(subject))


_SYSTEM = ("You read one request sent to an engineering knowledge base. Reply with JSON only: "
           '{"subject": <the product, system, component or agent the request is about, as written in it, or null>, '
           '"topic": <what is asked about it, a few words>, "kind": one of "doc_question" (a question the documentation answers), '
           '"dev_request" (the person wants to add, build, change or fix something), "locate" (where in the code something is), '
           '"vague" (no subject and too broad to act on)}')


def _refine(question: str, base: Analysis, chat: Callable[..., str]) -> Analysis:
    try:
        got = json.loads(re.search(r"\{.*\}", chat(_SYSTEM, question[:600], max_tokens=80), re.S).group(0))
        subject = got.get("subject")
        terms = _terms(subject) if isinstance(subject, str) and len(subject) <= 60 else base.subject_terms if subject is not None else ()
        # A subject the request never says is a guess; it would make the evidence check refuse real answers.
        said = set(_terms(question)) | {w.rstrip("s") for w in _terms(question)}
        # The model also names plain phrases ("push notifications", "provider outage") as the subject, and every page was
        # then set aside. Its subject counts only when the person wrote it as a name (a capital letter inside the
        # request), and never over one the rules found. ponytail: a product typed in lower case on a documentation
        # question gets no subject check; match names against page titles if that shows up in the feedback report.
        named = {w.lower() for w in re.findall(r"(?<=\S\s)[A-Z][A-Za-z0-9]*", question)}
        typed = {_terms(m.group(1)) for m in (*_POSS.finditer(question.lower()), *_TYPED.finditer(question.lower()))}  # "the intake agent"
        if base.subject_terms or not all(t in said or t.rstrip("s") in said for t in terms) or not (named & set(terms) or terms in typed):
            terms = base.subject_terms
        kind = got.get("kind") if got.get("kind") in KINDS else base.kind
        if kind == "vague" and base.kind != "vague":
            kind = base.kind  # only the rules may call a request vague: the model widened it to questions with a specific topic, or none at all
        # The lookups search with the topic, so it keeps the user's own words; the model's wording is added to them, never put in their place.
        topic = base.topic if base.kind == "vague" or not isinstance(got.get("topic"), str) else " ".join(dict.fromkeys(f"{base.topic} {got['topic'][:80]}".split()))
        return Analysis(" ".join(terms) or None, topic, kind, terms)
    except Exception as exc:  # malformed reply, outage, anything: the rules' answer stands
        log.warning("question analysis model failed (%s): using the rules", type(exc).__name__)
        return base


def analyse(question: str, chat: Callable[..., str] | None = None) -> Analysis:
    base = _rules(question)
    if _PICKED.search(question):  # the person named the subject: a model's "none" must not undo it
        return base
    return _refine(question, base, chat) if chat and os.environ.get("KB_LLM") else base


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def on_subject(terms: tuple[str, ...] | list[str], *texts: str) -> bool:
    """Is the subject present in the page (give its title first, then its body)?
    The smallest rule that holds: all the subject's words ADJACENT, in order or (for two words) reversed, case,
    plural, hyphen/underscore/space and CamelCase ignored ("intake agent" = Intake-Agent =
    intake_agent = IntakeAgent = "agents of intake"-style swaps), or every subject word in the title.
    Not "all words somewhere on the page": a long page about another product holds "requirement" and "agent"
    apart. Page-level, so a passage that says "the queue" counts when its page is about the subject."""
    want = [_stem(t) for t in terms]
    if not want:
        return True
    n = len(want)
    for i, text in enumerate(texts):
        toks = [_stem(t) for t in re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower())]
        for w in ([want, want[::-1]] if n == 2 else [want]):
            if any(toks[j:j + n] == w for j, t in enumerate(toks) if t == w[0]):
                return True
        if "".join(want) in toks or (i == 0 and set(want) <= set(toks)):
            return True
    return False


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")  # everything but tab, newline and carriage return


def text_problem(value, limit: int | None = None, words: bool = False) -> str | None:
    """Why this request field cannot be used, or None. Rejected, not cleaned: a request with control characters
    (NUL, escape sequences) is not one a person typed, and nothing altered silently should reach logs, the text index or a model."""
    if not isinstance(value, str):
        return "must be text"
    if limit and not 0 < len(value.strip()) <= limit:
        return f"must be 1-{limit} characters"
    if _CONTROL.search(value):
        return "must not contain control characters"
    if words and not any(c.isalnum() for c in value):
        return "ask a question in words"
    return None


def fields_problem(req: dict, limit: int | None = None, words: bool = False) -> str | None:
    """The first thing wrong with a request's question / previous / agentic fields (one check for the console and /api/read)."""
    for name, lim, need in (("question", limit, words), ("previous", limit, False)):
        if name == "previous" and req.get(name) is None:
            continue
        why = text_problem(req.get(name), lim, need)
        if why:
            return why if why == "ask a question in words" else f"{name} {why}"
    if not isinstance(req.get("agentic", False), bool):
        return "agentic must be true or false"
    return None


# A product or component the request names in CamelCase ("PgHarbor", "NodeLogCompression") must be mentioned
# somewhere on the pages read, title or body: on topic-alike pages the re-ranker scored passages 0.3-0.9
# for a system the knowledge base has never heard of, on the first read and again on a retry. Only names with
# an inner capital: a plain capitalised word may be a person ("as agreed with Priya") and proves nothing.
_NAME = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
# A product written as a name, two to four Capitalised words not opening a sentence ("in Billing Gateway"): if no page read
# mentions it, the request is about something these pages do not cover, and another product's page must not answer it.
_TITLED = re.compile(r"(?<![.?!:]\s)(?<!^)\b([A-Z][a-z0-9]+(?:[ -][A-Z][a-z0-9]+){1,3})\b")


def spellfix(question: str, pages: list[dict]) -> str:
    """Correct misspelt words against the fetched pages' own vocabulary ("kuberentes"
    -> "kubernetes"). Only words the pages never use, five letters or longer."""
    vocab = {w.lower() for p in pages for w in re.findall(r"[A-Za-z]{4,}", f"{p['title']} {p['body']}")}
    def fix(m: re.Match) -> str:
        w = m.group(0)
        if len(w) < 5 or w.lower() in vocab:
            return w
        close = difflib.get_close_matches(w.lower(), vocab, n=1, cutoff=0.85)
        return close[0] if close else w
    return re.sub(r"[A-Za-z]+", fix, question)


def unknown_names(question: str, pages: list[dict]) -> list[str]:
    """CamelCase names and Capitalised multi-word names in the request that none of these pages mentions (a plural counts:
    "CronJobs"; hyphen or space between words alike)."""
    text = "\n".join(f"{p['title']}\n{p.get('body', '')}" for p in pages).lower().replace("-", " ")
    names = {n.lower().replace("-", " "): n for n in [*_NAME.findall(question), *_TITLED.findall(question.strip())]}
    return [n for low, n in names.items() if pages and low not in text and low.removesuffix("s") not in text]
