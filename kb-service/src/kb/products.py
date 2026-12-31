"""Which product a page belongs to: its space (map data: a space key and name, never body text).

Two rules on the answer path (kb.agent_kb_layer), so an answer never rests on another product's page:
  named  the request names a product (a space's name or key, as words): pages of other spaces are not evidence.
  mixed  it names none, and the passages that passed the evidence gate come from more than one space: the request is
         asked back ("which one?") instead of answered, since an answer would pick a product for the person.
Pages without a space (code, commits, tickets) belong to none and are never filtered by these rules.
ponytail: one product per space. A knowledge base whose product spans several spaces (team spaces) would be asked back
needlessly; map spaces to products in Settings if that shows up.
"""
from __future__ import annotations

from kb.grounding import EVIDENCE_GATE
from kb.question import _terms, on_subject


def space(page: dict) -> str:
    return page.get("space_name") or page.get("space") or ""


def title_name(page: dict) -> str:
    """The product name a page's title gives, when its space key is a short form of it: "Pactline: Contract Templates" in
    space PACT names "Pactline". The part before ": ", whose first word starts with the key; else ""."""
    head, key = page.get("title", "").partition(": ")[0], page.get("space", "").lower()
    return head if ": " in page.get("title", "") and len(key) >= 3 and head.lower().startswith(key) and len(head.split()) <= 4 else ""


def key_names(key: str, name: str) -> bool:
    """Does a space key name its product in a request? Only when it is the product's name or a short form of it (ORBIT for
    "Orbit Notify", PACT for "Pactline", or no other name): a key that is a code beside an unrelated name (API for
    "Developer Portal", OPS, DOCS) is an ordinary word in a request ("the api rate limit"), not the product.
    ponytail: a product whose own name starts with a common word (DEV for "Development Hub") still matches that word."""
    return bool(key) and (not name or name.lower() == key.lower() or name.split()[0].lower().startswith(key.lower()))


def names_space(question: str, key: str, name: str, title: str = "") -> bool:
    """The request names this space: by its name, its key (key_names), or the product name its titles give."""
    return any(t and on_subject(_terms(t), question) for t in {name, key if key_names(key, name) else "", title})


def named(question: str, pages: list[dict]) -> set[str]:
    """The spaces among these pages that the request names (names_space)."""
    out = set()
    for p in pages:
        if (s := space(p)) and s not in out and names_space(question, p.get("space", ""), p.get("space_name") or "", title_name(p)):
            out.add(s)
    return out


def keep_named(pool: list[dict], spaces: set[str]) -> list[dict]:
    """Rule `named`: only pages of the named spaces, and pages that belong to no space."""
    return [p for p in pool if not space(p) or space(p) in spaces] if spaces else pool


def mixed(sources) -> list[str]:
    """Rule `mixed`: the distinct spaces of the gate-passing passages (each source's own space), when there are two or more."""
    found = [s for s in dict.fromkeys(s.space for s in sources if (s.relevance or 0) >= EVIDENCE_GATE) if s]
    return found if len(found) > 1 else []
