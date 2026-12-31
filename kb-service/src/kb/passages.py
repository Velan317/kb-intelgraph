"""Passages of the pages read: how a page is split, what a passage is embedded as, the section it lies under, and what
passages are ranked against. Shared by the question path (kb.agent_kb_layer) and kb.precompute, so both split alike."""
from __future__ import annotations

import re

from kb.confluence_search import requirement_to_terms
from kb.security_validation import IngestionArtifact
from kb.understanding import chunk_document, classify_document

# A code passage from a test file: evidence for code questions only, never for a documentation question.
TEST_FILE = re.compile(r"(?:^|/)(?:tests?|spec|__tests__)/|(?:^|/)test_[\w.-]+|_test\.\w+\b|\.(?:spec|test)\.\w+\b")


def _artifact(page: dict) -> IngestionArtifact:
    return IngestionArtifact(artifact_id=f"confluence-{page['id']}", filename=f"{page['id']}.txt", source="confluence",
                             content=f"{page['title']}\n\n{page['body']}".encode(), declared_content_type="text/plain")


def passages(pages: list[dict]) -> list[tuple]:
    """(artifact, chunk, doc_type) for every passage of every page: the one splitting used both
    when a question is answered and when pages are embedded ahead of time (kb.precompute)."""
    out = []
    for page in pages:
        artifact = _artifact(page)
        doc_type = classify_document(artifact)
        out += [(artifact, chunk, doc_type) for chunk in chunk_document(artifact, doc_type)]
    return out


def embedding_text(artifact: IngestionArtifact, chunk) -> str:
    """What a passage is embedded as - the one definition both the question path and kb.precompute
    use, so stored vectors always match. Plain passage text: prefixing the page title (contextual
    retrieval) changed no answer on the 88-question replay, so it is not worth re-embedding for."""
    return chunk.text


def _ranked_on(question: str, query: str) -> str:
    """What passages are ranked against. A follow-up ("who has to approve raising it?") leads with its own words, then the
    topic words of the conversation's opening question: the whole thread first let the earlier questions' passages win."""
    opening = query.splitlines()[0] if query != question else ""
    return f"{question} ({' '.join(requirement_to_terms(opening))})" if opening else question


def _section(page: dict, heading: str | None) -> dict | None:
    """The section a passage lies under (understanding.sections), linked only when it has one: the graph's matched section
    when it is that very heading (its link), else the heading with Confluence's anchor (spaces as "-"). None: the page link."""
    if not heading or not page.get("url") or heading == page["title"]:
        return None
    g = page.get("section")
    return g if g and g.get("text") == heading else {"text": heading, "anchor": heading.replace(" ", "-")}
