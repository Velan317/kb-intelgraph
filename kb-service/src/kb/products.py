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


def named(question: str, pages: list[dict]) -> set[str]:
    """The spaces among these pages that the request names, by name or key ("orbit" names space ORBIT)."""
    out = set()
    for p in pages:
        if (s := space(p)) and s not in out and any(
                t and on_subject(_terms(t), question) for t in {s, p.get("space", "")}):
            out.add(s)
    return out


def keep_named(pool: list[dict], spaces: set[str]) -> list[dict]:
    """Rule `named`: only pages of the named spaces, and pages that belong to no space."""
    return [p for p in pool if not space(p) or space(p) in spaces] if spaces else pool


def mixed(sources, pages: list[dict]) -> list[str]:
    """Rule `mixed`: the distinct spaces of the gate-passing passages, when there are two or more; else []."""
    by_title = {p["title"]: space(p) for p in pages}
    found = list(dict.fromkeys(by_title.get(s.title, "") for s in sources if (s.relevance or 0) >= EVIDENCE_GATE))
    found = [s for s in found if s]
    return found if len(found) > 1 else []
