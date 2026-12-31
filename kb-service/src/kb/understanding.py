"""M4 — Understanding: Classify, Chunk, Enrich (+ Entity & Relationship
Extraction, dormant for Instance 1 but part of the full platform).

Adaptive chunking per document type, per the engagement's own earlier
decision ("different document types deserve different chunking
strategies") — heading/paragraph-aware for prose, method-boundary-aware
for Java, statement-aware for SQL, top-level-key-aware for YAML.

Entity/relationship extraction here is regex-heuristic, not a real NER
model (none installed or confirmed available) — good enough to feed M9's
dependency cascade, not claimed to be more than that.
"""
from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel

from kb.security_validation import IngestionArtifact


class DocType(str, Enum):
    JIRA_ISSUE = "jira_issue"
    CONFLUENCE_PAGE = "confluence_page"
    JAVA_SOURCE = "java_source"
    SQL_SCRIPT = "sql_script"
    YAML_CONFIG = "yaml_config"
    UNKNOWN = "unknown"


class Chunk(BaseModel):
    chunk_id: str
    artifact_id: str
    seq: int
    text: str


_EXT_TO_DOCTYPE = {
    ".java": DocType.JAVA_SOURCE,
    ".sql": DocType.SQL_SCRIPT,
    ".yaml": DocType.YAML_CONFIG,
    ".yml": DocType.YAML_CONFIG,
}

_JAVA_METHOD_BOUNDARY = re.compile(
    r"\n(?=\s*(?:public|private|protected)[^\n{]*\([^)]*\)\s*\{)"
)
_ENTITY_PATTERN = re.compile(
    r"\b[A-Z][a-zA-Z]+(?:(?:[A-Z][a-zA-Z]+)|(?:\s[A-Z][a-zA-Z]+)){1,4}\b"
)  # CamelCase compounds (AuthenticationService) and Title Case phrases (Authentication Service)


def classify_document(artifact: IngestionArtifact) -> DocType:
    if artifact.source == "jira":
        return DocType.JIRA_ISSUE
    if artifact.source == "confluence":
        return DocType.CONFLUENCE_PAGE
    for ext, doc_type in _EXT_TO_DOCTYPE.items():
        if artifact.filename.endswith(ext):
            return doc_type
    return DocType.UNKNOWN


# Chunk size bounds, in characters (~4 chars/token). MIN stops headings and
# one-liners becoming their own chunk (a bare title used to outrank the
# paragraph that actually answered the query); MAX keeps a chunk inside the
# embedding/re-ranking models' 512-token window and bounds the LLM context
# at roughly top_k x MAX.
MIN_CHUNK_CHARS = 250
MAX_CHUNK_CHARS = 1500


def _prose_blocks(text: str) -> list[str]:
    """Blank-line paragraphs, except a fenced ``` code block is kept whole
    (splitting inside one produced junk chunks like a lone "JSON")."""
    blocks, current, in_fence = [], [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not line.strip() and not in_fence:
            if current:
                blocks.append("\n".join(current).strip())
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current).strip())
    return [b for b in blocks if b]


def _is_heading(block: str) -> bool:
    return block.lstrip().startswith("#")


def _only_headings(text: str) -> bool:
    return all(_is_heading(b) for b in text.split("\n\n") if b.strip())


def _split_oversized(block: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split at line boundaries; a single line longer than the limit is hard-cut."""
    if len(block) <= limit:
        return [block]
    pieces, current = [], ""
    for line in block.splitlines():
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        pieces.append(current)
    return [p.strip() for p in pieces if p.strip()]


def _chunk_prose(text: str) -> list[str]:
    """Paragraph-aware with size bounds: short blocks (headings, one-liners)
    merge forward into the text they introduce, until MIN is reached; nothing
    exceeds MAX."""
    blocks = [piece for block in _prose_blocks(text) for piece in _split_oversized(block)]
    chunks: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if _is_heading(block) and current and not _only_headings(current):
            # a new section starts a new chunk even if the previous one is short:
            # merging across a heading glued unrelated topics together (a JSON
            # example + the Kafka topics section) and buried the answer
            chunks.append(current)
            current = block
        elif current and len(current) >= MIN_CHUNK_CHARS:
            chunks.append(current)
            current = block
        elif len(candidate) > MAX_CHUNK_CHARS:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        if (chunks and len(current) < MIN_CHUNK_CHARS and not _is_heading(current)
                and len(chunks[-1]) + 2 + len(current) <= MAX_CHUNK_CHARS):
            chunks[-1] = f"{chunks[-1]}\n\n{current}"  # short tail joins the chunk before it
        else:
            chunks.append(current)
    return chunks


def _chunk_java(text: str) -> list[str]:
    parts = _JAVA_METHOD_BOUNDARY.split(text)
    return [p.strip() for p in parts if p.strip()]


def _chunk_sql(text: str) -> list[str]:
    statements = text.split(";")
    return [f"{s.strip()};" for s in statements if s.strip()]


def _chunk_yaml(text: str) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line and not line[0].isspace() and current:
            chunks.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        chunks.append("\n".join(current))
    return [c.strip() for c in chunks if c.strip()]


_CHUNKERS = {
    DocType.JIRA_ISSUE: _chunk_prose,
    DocType.CONFLUENCE_PAGE: _chunk_prose,
    DocType.JAVA_SOURCE: _chunk_java,
    DocType.SQL_SCRIPT: _chunk_sql,
    DocType.YAML_CONFIG: _chunk_yaml,
    DocType.UNKNOWN: _chunk_prose,
}


def chunk_document(artifact: IngestionArtifact, doc_type: DocType) -> list[Chunk]:
    text = artifact.content.decode("utf-8", errors="replace")
    pieces = _CHUNKERS[doc_type](text)
    return [
        Chunk(chunk_id=f"{artifact.artifact_id}-{i}", artifact_id=artifact.artifact_id, seq=i, text=piece)
        for i, piece in enumerate(pieces)
    ]


_MD_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$")


def sections(chunks: list[Chunk]) -> dict[str, str]:
    """chunk_id -> the heading its text lies under: the last Markdown heading before the chunk's first line of text (one
    the chunk opens with, else the last one of the chunks before it, in order). Headings inside ``` fences are code."""
    out, current, fence = {}, None, False
    for c in sorted(chunks, key=lambda c: c.seq):
        opened = False
        for line in c.text.splitlines():
            if line.lstrip().startswith("```"):
                fence = not fence
            m = None if fence else _MD_HEADING.match(line.strip())
            if m and not opened:
                current = " ".join(m.group(1).split())
            elif line.strip() and not m and not opened:
                opened = True
                if current:
                    out[c.chunk_id] = current
            elif m:
                current = " ".join(m.group(1).split())  # a later heading in this chunk is what the next chunk lies under
    return out


def extract_entities(chunk: Chunk) -> set[str]:
    """CamelCase identifiers (code) and TitleCase phrases (prose) as candidate
    entities — heuristic, not a trained NER model."""
    return set(_ENTITY_PATTERN.findall(chunk.text))


def build_relationship_graph(entities_by_artifact: dict[str, set[str]]) -> dict[str, set[str]]:
    """Two artifacts are linked if they share at least one extracted entity."""
    graph: dict[str, set[str]] = {aid: set() for aid in entities_by_artifact}
    artifact_ids = list(entities_by_artifact)
    for i, a in enumerate(artifact_ids):
        for b in artifact_ids[i + 1 :]:
            if entities_by_artifact[a] & entities_by_artifact[b]:
                graph[a].add(b)
                graph[b].add(a)
    return graph


def demo() -> None:
    from kb.ingestion import CodeConnector, ConfluenceConnector, JiraConnector

    jira_artifacts = JiraConnector().fetch_since()
    confluence_artifacts = ConfluenceConnector().fetch_since()
    code_artifacts = CodeConnector().fetch_since()

    assert classify_document(jira_artifacts[0]) == DocType.JIRA_ISSUE
    assert classify_document(confluence_artifacts[0]) == DocType.CONFLUENCE_PAGE
    java_artifact = next(a for a in code_artifacts if a.filename.endswith(".java"))
    assert classify_document(java_artifact) == DocType.JAVA_SOURCE

    java_chunks = chunk_document(java_artifact, DocType.JAVA_SOURCE)
    assert len(java_chunks) >= 3  # class header + authenticateUser + invalidateSession
    assert any("authenticateUser" in c.text for c in java_chunks)

    sql_artifact = next(a for a in code_artifacts if a.filename.endswith(".sql"))
    sql_chunks = chunk_document(sql_artifact, DocType.SQL_SCRIPT)
    assert len(sql_chunks) == 3  # 2 CREATE TABLE + 1 SELECT

    yaml_artifact = next(a for a in code_artifacts if a.filename.endswith(".yaml"))
    yaml_chunks = chunk_document(yaml_artifact, DocType.YAML_CONFIG)
    assert len(yaml_chunks) == 3  # server, auth, billing top-level keys

    # entities shared between a Jira ticket and a Confluence page should link them
    login_issue = next(a for a in jira_artifacts if "PROJ-101" in a.artifact_id)
    auth_page = next(a for a in confluence_artifacts if "5501" in a.artifact_id)

    def all_entities(artifact: IngestionArtifact, doc_type: DocType) -> set[str]:
        entities: set[str] = set()
        for chunk in chunk_document(artifact, doc_type):
            entities |= extract_entities(chunk)
        return entities

    entities_by_artifact = {
        login_issue.artifact_id: all_entities(login_issue, DocType.JIRA_ISSUE),
        auth_page.artifact_id: all_entities(auth_page, DocType.CONFLUENCE_PAGE),
    }
    graph = build_relationship_graph(entities_by_artifact)
    assert graph[login_issue.artifact_id] == {auth_page.artifact_id}
    print("understanding demo OK", {k: sorted(v) for k, v in entities_by_artifact.items()})


if __name__ == "__main__":
    demo()
