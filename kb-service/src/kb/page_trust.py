"""Which page to trust when a correct page and an outdated copy both answer.

Trust is evidence about the PAGE, worked out from what the fetch returned, with no model call:
  trusted   an explicit label says it was checked (KB_TRUST_LABELS: verified, approved, generated-from-code)
  doubtful  a label or status says it is out of date (KB_DISTRUST_LABELS: deprecated, outdated, archived, draft),
            its title marks it as a copy or old version, a cleaner page has the same title, an older page has
            the same title, or intelgraph says the code it describes changed after the page was last edited
  normal    none of the above

It is used for one thing: when passages that cleared the evidence gate come from both a doubtful and a
non-doubtful page, the doubtful page's passages are set aside and listed. If only doubtful pages cleared the
gate they are kept and the context carries a note. A page is never hidden when it is the only evidence.

Title rule (conservative): a marker word counts only where a person writes a status, not where it is part
of the subject. That is: inside brackets "(old)", "[draft]"; at the start or end next to a separator
"DRAFT - Policy", "Policy - old"; as "copy of X" or "X copy"; or a trailing duplicate counter "(2)". So
"Backup policy" and "Draft beer supplier list" are normal.
Limits: two pages that both look clean but disagree are not resolved here. Labels are used only when the
fetch supplies them (the Confluence page read does not today); dates need `modified` on the page.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

MARKERS = {"copy", "draft", "old", "deprecated", "obsolete", "outdated", "archived", "archive", "wip", "scratch",
           "superseded", "backup", "temp", "tmp"}
_WORD = "|".join(sorted(MARKERS))
_BRACKET = re.compile(r"[(\[{][^)\]}]*\b(?:%s)\b[^)\]}]*[)\]}]" % _WORD, re.I)
_EDGE = re.compile(r"^\s*(?:%s)\b\s*[-:|–—]|[-:|–—]\s*(?:%s)\W*$" % (_WORD, _WORD), re.I)
_COPY = re.compile(r"^\s*copy of\b|\bcopy\s*$", re.I)
_COUNTER = re.compile(r"\(\d{1,2}\)\s*$")
_NOISE = re.compile(r"[(\[{][^)\]}]*\b(?:%s)\b[^)\]}]*[)\]}]|\(\d{1,2}\)|\b(?:copy of|%s)\b|[^\w\s]" % (_WORD, _WORD), re.I)
OLDER_DAYS = 30  # tie-breaker only: a same-title page edited this much earlier than another


def _labels(var: str, default: str) -> set[str]:
    return {x.strip().lower() for x in os.environ.get(var, default).split(",") if x.strip()}


def _when(page: dict) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(page.get("modified") or page.get("updated") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def topic(title: str) -> str:
    """The title without status words, brackets, version numbers and punctuation."""
    return " ".join(_NOISE.sub(" ", title).lower().split())


def _clean(title: str) -> bool:
    """No status word, bracket or counter in the title."""
    return topic(title) == " ".join(re.sub(r"[^\w\s]", " ", title.lower()).split())


def title_marker(title: str) -> str | None:
    """The reason a title marks a non-authoritative copy, or None."""
    for rx, why in ((_BRACKET, "marked in brackets"), (_EDGE, "status word next to a separator"),
                    (_COPY, "named as a copy"), (_COUNTER, "duplicate counter")):
        if m := rx.search(title):
            return f"title {why}: {m.group(0).strip()!r}"
    return None


def assess(page: dict, pages: list[dict] = ()) -> dict:
    """{"level": trusted|normal|doubtful, "reasons": [plain words]} for one fetched page.
    `pages` are the other pages fetched for the same request; `page["graph_stale"]` is intelgraph's flag."""
    distrust = _labels("KB_DISTRUST_LABELS", "deprecated,outdated,archived,draft")
    trust = _labels("KB_TRUST_LABELS", "verified,approved,generated-from-code")
    have = {str(x).lower() for x in (page.get("labels") or [])} | ({str(page["status"]).lower()} if page.get("status") else set())
    doubts = []
    if bad := sorted(have & distrust):
        doubts.append("labelled " + ", ".join(bad))
    if why := title_marker(page["title"]):
        doubts.append(why)
    mine, when = topic(page["title"]), _when(page)
    same = [o for o in pages if o.get("id") != page.get("id") and mine and topic(o["title"]) == mine]
    for o in same:  # a page on the same topic whose title carries no status word at all
        if _clean(o["title"]) and not _clean(page["title"]):
            doubts.append(f"another page has the same title without the marker: {o['title']!r}")
            break
    else:
        for o in same:  # age: only against a same-title page, only when both have dates
            theirs = _when(o)
            if when and theirs and (theirs - when).days >= OLDER_DAYS:
                doubts.append(f"an updated page with the same title exists: {o['title']!r}")
                break
    if page.get("graph_stale"):
        doubts.append("the code it describes changed after the page was last edited")
    if have & trust and not (have & distrust):
        return {"level": "trusted", "reasons": ["labelled " + ", ".join(sorted(have & trust))]}
    return {"level": "doubtful" if doubts else "normal", "reasons": doubts}


def prefer_trusted(sources: list, gap: float = 0.02) -> None:
    """In place: a trusted source overtakes the normal one just above it when their scores are within `gap`."""
    for i in range(len(sources) - 1):
        a, b = sources[i], sources[i + 1]
        if a.trust == "normal" and b.trust == "trusted" and (a.relevance or 0) - (b.relevance or 0) <= gap:
            sources[i], sources[i + 1] = b, a


def arbitrate(sources: list, pages: list[dict], gate: float) -> tuple[list, list[dict], str]:
    """(sources kept and relabelled S1..Sn, set_aside entries, trust_note). Sets `.trust` on every source."""
    by_title = {p["title"]: assess(p, pages) for p in pages}
    for s in sources:
        s.trust = by_title.get(s.title, {"level": "normal"})["level"]
    cleared = [s for s in sources if (s.relevance or 0) >= gate]
    good = [s for s in cleared if s.trust != "doubtful"]
    bad = [s for s in cleared if s.trust == "doubtful"]
    if bad and good:
        favour = list(dict.fromkeys(s.title for s in good))
        gone = {s.title for s in bad}
        aside = [{"title": t, "reasons": by_title[t]["reasons"], "in_favour_of": favour} for t in dict.fromkeys(s.title for s in bad)]
        sources = [s for s in sources if s.title not in gone]
        prefer_trusted(sources)
        for i, s in enumerate(sources, 1):
            s.label = f"S{i}"
        return sources, aside, ""
    if bad and not good:
        t = bad[0].title
        return sources, [], f"the evidence comes from a page that looks outdated ({t}): " + "; ".join(by_title[t]["reasons"])
    prefer_trusted(sources)
    for i, s in enumerate(sources, 1):
        s.label = f"S{i}"
    return sources, [], ""
