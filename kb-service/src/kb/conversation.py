"""The console's conversation: follow-ups, and answers to our own question back, continue the request instead of starting over.

    resolve("and what is its longest wait?", turns)  -> previous = the thread's questions, carry = cited page ids + products
    resolve("Orbit Notify", turns after "Which one do you mean?")  -> "<the original request> (subject: orbit-notify)"

Session memory only: in this process, never written to disk, per person (their caller hash), at most TURNS turns, forgotten AGE
seconds after the last turn, on sign-out and when the person starts a new conversation. What is kept is the person's own words,
the products (spaces) and ids of the pages earlier answers cited, and our last question back with its choices (map data):
never page text and never an answer, so nothing read outlives the request that read it. No model call: rules only.
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict

from kb.question import _PICKED, _terms, on_subject

TURNS, AGE, PEOPLE = 8, 1800, 5000  # turns per person, seconds since the last turn, people held (oldest dropped first)
THREAD = 3  # questions of a thread kept as the follow-up's context: its opening question and the latest ones

_HELLO = re.compile(r"^\s*(?:hi|hello|hey|hiya|good (?:morning|afternoon|evening)|thanks|thank you|thx|cheers|ok|okay|bye|great|cool)"
                    r"(?:\s+(?:there|again|a lot|so much|you))*[\s!.,:)]*$", re.I)
_ABILITY = re.compile(r"^\s*(?:what can (?:you|i) (?:do|ask)(?: you)?|what do you do|who are you|what are you|how do(?:es)? (?:you|this) work|"
                      r"help|what is this)\s*[?!.]*\s*$", re.I)
CAPABILITY = ("I answer questions from your organisation's documentation, tickets and code, reading only what you can open "
              "yourself, and every sentence I give cites the page it comes from. Ask about a product, a setting, a limit, a "
              "runbook step, or where something is handled in the code. If the pages do not say, I tell you so instead of guessing.")
_LEAD = re.compile(r"^\s*(?:and|also|plus|but|so|then|ok(?:ay)?,?\s+(?:and|so)?|what about|how about|same (?:for|with)|"
                   r"and what about|and how about)\b", re.I)
_PRONOUN = re.compile(r"\b(?:it|its|it's|they|them|their|theirs|he|she|his|her)\b|\b(?:is|does|did|was|can|could|will|would)\s+(?:that|this)\b"
                      r"|\b(?:that|this|those|these)\s*[?.!]*\s*$", re.I)
_ORDINAL = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
            "last": -1, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "one": 1, "two": 2, "three": 3}
_PICK_ORDINAL = re.compile(r"^\s*(?:the\s+|number\s+|option\s+|#)?(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last|[1-5])"
                           r"(?:\s+one)?\s*[.!]*\s*$", re.I)
_QUESTIONISH = re.compile(r"\?|^\s*(?:what|which|how|why|when|where|who|is|are|does|do|can|could|should|i |we |please|tell)\b", re.I)


_GREETING = re.compile(r"^\s*(?:hi|hello|hey|hiya|good (?:morning|afternoon|evening))(?:\s+there)?[\s!.,:]+", re.I)
_THANKS = re.compile(r"^\s*(?:thanks|thank you|thx|cheers|great|cool|ok|okay|bye)(?:\s+(?:a lot|so much|you|again))*[\s!.,:)]*$", re.I)
_DROP = re.compile(r"^\s*(?:never ?mind|forget it|cancel|no thanks|none of (?:these|them|those))[\s!.,]*$", re.I)


def small_talk(question: str) -> str | None:
    """A greeting, thanks or "what can you do" (also after a greeting: "hi, what can you do?"): the reply, given without any
    read. None for anything else, a greeting followed by a real question included: that question is read."""
    rest = _GREETING.sub("", question + " ").strip()
    if _ABILITY.match(rest):
        return CAPABILITY
    if _DROP.match(question):
        return "All right. Ask me anything about your documentation, tickets or code."
    if _THANKS.match(question):
        return "You are welcome. Ask another question whenever you like."
    if not rest or _HELLO.match(question):
        return "Hello. " + CAPABILITY
    return None


def looks_followup(question: str) -> bool:
    """Leans on what came before: opens with "and", "what about", ..., or points back with a pronoun ("its retry limit")."""
    return bool(_LEAD.search(question) or _PRONOUN.search(question))


def matches(reply: str, choices: list[dict]) -> list[dict]:
    """The choices the person's reply to our question back picks: by position ("the second one"), else the choices whose
    name the reply is exactly, else the ones it is part of or that it names ("orbit" for Orbit Notify and Orbit Billing: two).
    A question or a long reply is a new request, not a pick: []."""
    if m := _PICK_ORDINAL.match(reply):
        n = _ORDINAL[m.group(1).lower()]
        return [choices[n if n < 0 else n - 1]] if choices and (n < 0 or n <= len(choices)) else []
    words = _terms(reply)
    if not words or len(reply.split()) > 4 or _QUESTIONISH.search(reply):
        return []
    exact = [c for c in choices if words in (_terms(c["subject"]), _terms(c.get("label", "")))]
    return exact or [c for c in choices if on_subject(words, c["subject"], c.get("label", "")) or on_subject(_terms(c["subject"]), reply)]


def pick(reply: str, choices: list[dict]) -> str | None:
    """The subject the reply picks, only when it picks exactly ONE choice; with no choices offered ("which system?"), a short
    name the person typed. None: not an answer to the question (or ambiguous: see resolve)."""
    got = matches(reply, choices)
    if len(got) == 1:
        return got[0]["subject"]
    if not choices and _terms(reply) and len(reply.split()) <= 4 and not _QUESTIONISH.search(reply) and not _DROP.match(reply):
        return " ".join(reply.strip(" .!").split())
    return None


def resolve(question: str, turns: list[dict], names_other_product=lambda q, spaces: False) -> dict:
    """-> {question, previous, carry, followup, resolved} (+ ask_again: our question again, with only the choices the reply
    could mean). question: what to read (the original request plus the chosen subject
    when this answers our question back); previous: the thread so far, for a follow-up; carry: {"pages", "spaces"} of the earlier
    answers. names_other_product(question, spaces): the request names a product other than these (a new topic, not a follow-up)."""
    out = {"question": question, "previous": None, "carry": None, "followup": False, "resolved": False}
    last = turns[-1] if turns else None
    if not last:
        return out
    asked = last.get("clarify")
    if asked and len(several := matches(question, asked.get("choices") or [])) > 1:  # "orbit" for two Orbit products: ask again
        return {**out, "ask_again": {"question": "Which one do you mean?", "choices": several}}
    if asked and (chosen := pick(question, asked.get("choices") or [])) is not None:
        base = _PICKED.sub("", last["question"]).strip()
        return {**out, "question": f"{base} (subject: {chosen})", "previous": last.get("previous"), "carry": last.get("carry"),
                "followup": True, "resolved": True}
    if not looks_followup(question) or names_other_product(question, last.get("spaces") or []):
        return out
    thread = last.get("thread") or [last["question"]]
    return {**out, "previous": "\n".join(dict.fromkeys([thread[0], *thread[-(THREAD - 1):]])), "followup": True,
            "carry": {"pages": list(last.get("pages") or []), "spaces": list(last.get("spaces") or [])}}


def turn(resolved: dict, cited: list, clarify: dict | None) -> dict:
    """What the next turn may lean on. cited: the Sources the answer cited (or the evidence, when nothing was written)."""
    carry = resolved.get("carry") or {}
    before = (resolved.get("previous") or "").split("\n") if resolved["followup"] else []
    return {"question": resolved["question"], "previous": resolved.get("previous"), "carry": resolved.get("carry"), "clarify": clarify,
            "thread": [q for q in dict.fromkeys([*before, resolved["question"]]) if q][-THREAD:],
            "pages": [s.page_id for s in cited if s.page_id] or list(carry.get("pages") or []),
            "spaces": list(dict.fromkeys(s.space for s in cited if s.space)) or list(carry.get("spaces") or [])}


class Conversations:
    """Per-person turns, in memory. ponytail: one process (the app runs one); per-replica memory if it ever scales out,
    which would only make a follow-up on another replica start a new conversation."""

    def __init__(self):
        self._by: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
        self._lock = threading.Lock()

    def turns(self, who: str) -> list[dict]:
        with self._lock:
            at, got = self._by.get(who, (0.0, []))
            if time.time() - at > AGE:
                self._by.pop(who, None)
                return []
            return list(got)

    def add(self, who: str, entry: dict) -> int:
        with self._lock:
            got = [*self._by.pop(who, (0.0, []))[1], entry][-TURNS:]
            self._by[who] = (time.time(), got)
            while len(self._by) > PEOPLE:
                self._by.popitem(last=False)
            return len(got)

    def clear(self, who: str) -> None:
        with self._lock:
            self._by.pop(who, None)


_CITE = re.compile(r"(\s*)\[(S\d+)\]")


def cited(answer: str, sources) -> dict:
    """The answer's [S1] labels -> {"text", "parts", "sources"}. parts is the answer as segments, {"text"} or {"cite": n}: the
    page links only cite segments, so "retries[2]" copied from a page stays text. One number per cited source; two labels
    for the same page section share it. A label no source holds is dropped, never numbered."""
    by, num, parts, out, pos = {s.label: s for s in sources}, {}, [], [], 0
    for m in _CITE.finditer(answer):
        parts.append({"text": answer[pos:m.start()]})
        pos = m.end()
        if not (s := by.get(m[2])):
            continue
        key = (s.url or s.title, (s.section or {}).get("anchor"))
        if key not in num:
            num[key] = len(num) + 1
            out.append({"n": num[key], "title": s.title, "url": s.url, "section": s.section})
        if not (parts[-1]["text"] == "" and len(parts) > 1 and parts[-2].get("cite") == num[key]):  # "[1][1]" -> "[1]"
            parts += [{"text": m[1]}, {"cite": num[key]}]
    merged: list[dict] = []
    for p in [*parts, {"text": answer[pos:]}]:
        if "text" in p and merged and "text" in merged[-1]:
            merged[-1] = {"text": merged[-1]["text"] + p["text"]}
        elif p.get("text") != "":
            merged.append(p)
    parts = [p for p in merged if p.get("text") != ""]
    return {"text": "".join(p.get("text", f"[{p.get('cite')}]") for p in parts), "parts": parts, "sources": out}


def _partial(ctx) -> dict:
    note = ((getattr(ctx, "live", None) or {}).get("notes") or {}).get("read")
    return {"read_note": "Some pages could not be read just now, so this answer rests on the pages that were read."} if note else {}
NARROW = "Try naming the product, or the exact words the documentation would use (a setting, an error code or a page title)."
LISTS = {"existing_work_found": "Some of this already exists: the code, changes and tickets are listed below.",
         "located": "Here is where it is handled in the code.", "nothing_found": "Nothing in the code or its history matches this."}


def reply(ctx, final: dict | None, clarify: dict | None, outcome: str, note: str | None = None) -> dict:
    """What the person reads first, like an assistant's reply: the answer in prose with numbered citations [1] that link to the
    page (or its section), a question back, or a plain "not found" that says what was looked at (counts and spaces of pages the
    person's own token opened, never other titles) and how to narrow. Built only from the checked answer: no new claims."""
    if clarify:
        text = clarify["question"]
        if getattr(ctx, "products", None):
            text += f" The matching pages come from {len(ctx.products)} products: {', '.join(ctx.products)}."
        return {"kind": "question", "text": text, "sources": []}
    if final and final.get("answer"):
        return {"kind": "answer", **cited(final["answer"], ctx.sources), **_partial(ctx),
                "missing": "Part of the draft could not be checked against the pages, so it was left out." if final.get("status") == "partial" else None}
    if note:
        return {"kind": "note", "text": note, "sources": []}
    if outcome in LISTS:
        return {"kind": "lists", "text": LISTS[outcome], "sources": []}
    spaces = getattr(ctx, "read_spaces", [])
    looked = f"I read {len(ctx.seen)} pages and items you can open" + (
        f", in {', '.join(spaces[:6])}" + (f" and {len(spaces) - 6} more spaces" if len(spaces) > 6 else "") if spaces else "")
    why = ctx.refusal_reason or ""
    if m := re.match(r"the request names (.+), which no page read mentions", why):
        text = f"I could not find anything about {m.group(1)}: no page mentions it. {looked}."
    elif m := re.match(r"the request asks about (.+), which no cleared passage contains", why):
        text = f"I could not find {m.group(1)}. {looked}, and none of them contains it."
    elif ctx.status == "ok":
        text = f"The pages I found touch on this, but none of them states the answer, so I will not guess. {looked}."
    elif not ctx.seen:
        text = "I could not find any page about this that you can open."
    else:
        text = f"I could not find this. {looked}, and none of them answers it."
    return {"kind": "not_found", "text": f"{text} {NARROW}", "sources": []}
