from kb.ingestion import CodeConnector, ConfluenceConnector, JiraConnector
from kb.security_validation import IngestionArtifact
from kb.understanding import (
    DocType,
    build_relationship_graph,
    chunk_document,
    classify_document,
    extract_entities,
)


def _java_artifact() -> IngestionArtifact:
    return next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".java"))


def _sql_artifact() -> IngestionArtifact:
    return next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".sql"))


def _yaml_artifact() -> IngestionArtifact:
    return next(a for a in CodeConnector().fetch_since() if a.filename.endswith(".yaml"))


def test_classify_by_source_and_extension():
    assert classify_document(JiraConnector().fetch_since()[0]) == DocType.JIRA_ISSUE
    assert classify_document(ConfluenceConnector().fetch_since()[0]) == DocType.CONFLUENCE_PAGE
    assert classify_document(_java_artifact()) == DocType.JAVA_SOURCE
    assert classify_document(_sql_artifact()) == DocType.SQL_SCRIPT
    assert classify_document(_yaml_artifact()) == DocType.YAML_CONFIG


def test_java_chunks_split_on_method_boundaries():
    chunks = chunk_document(_java_artifact(), DocType.JAVA_SOURCE)
    assert len(chunks) == 4  # header/fields, constructor, authenticateUser, invalidateSession
    assert any("authenticateUser" in c.text for c in chunks)
    assert any("invalidateSession" in c.text for c in chunks)


def test_sql_chunks_split_on_statements():
    chunks = chunk_document(_sql_artifact(), DocType.SQL_SCRIPT)
    assert len(chunks) == 3
    assert all(c.text.endswith(";") for c in chunks)


def test_yaml_chunks_split_on_top_level_keys():
    chunks = chunk_document(_yaml_artifact(), DocType.YAML_CONFIG)
    assert len(chunks) == 3
    assert chunks[0].text.startswith("server:")
    assert chunks[1].text.startswith("auth:")
    assert chunks[2].text.startswith("billing:")


def test_small_prose_document_stays_one_chunk():
    # ~300-char issue: summary, description and comments belong together;
    # splitting on every blank line made fragments too small to retrieve well
    jira = JiraConnector().fetch_since()[0]
    chunks = chunk_document(jira, DocType.JIRA_ISSUE)
    assert len(chunks) == 1
    assert jira.content.decode().split("\n\n")[0] in chunks[0].text


def test_prose_chunks_respect_min_and_max_size():
    from kb.understanding import MAX_CHUNK_CHARS, MIN_CHUNK_CHARS, _chunk_prose

    heading = "## Refund policy"
    paragraphs = [f"Paragraph {i}. " + "Refunds post a reversing ledger entry. " * 12 for i in range(6)]
    chunks = _chunk_prose("\n\n".join([heading, *paragraphs, "short tail"]))
    assert all(MIN_CHUNK_CHARS <= len(c) <= MAX_CHUNK_CHARS for c in chunks)
    assert chunks[0].startswith(heading) and "Paragraph 0" in chunks[0]  # heading merged into its body, not alone
    assert chunks[-1].endswith("short tail")  # tail joined, not dropped

    long_line = "x" * (MAX_CHUNK_CHARS * 2 + 10)
    split = _chunk_prose(long_line)
    assert all(len(c) <= MAX_CHUNK_CHARS for c in split) and "".join(split) == long_line  # cut, nothing lost


def test_new_section_heading_starts_a_new_chunk():
    from kb.understanding import _chunk_prose

    text = "#### Response Example\n\n```\n{\"status\": \"QUEUED\"}\n```\n\n### 8.5 Kafka Topics\n\n- dead-letter-queue: failed payloads."
    chunks = _chunk_prose(text)
    assert len(chunks) == 2 and chunks[1].startswith("### 8.5 Kafka Topics") and "dead-letter" in chunks[1]


def test_fenced_code_block_is_not_split_on_blank_lines():
    from kb.understanding import _chunk_prose

    text = "Schema follows.\n\n```\n{\n\n  \"page_id\": \"pay-wallet-007\"\n\n}\n```"
    assert _chunk_prose(text) == [text]


def test_entity_extraction_camelcase_and_titlecase():
    assert "AuthenticationService" in extract_entities(
        type("C", (), {"text": "class AuthenticationService {"})()
    )
    assert "Authentication Service" in extract_entities(
        type("C", (), {"text": "Suspect stale session cache in the Authentication Service."})()
    )


def test_relationship_graph_links_artifacts_sharing_entities():
    graph = build_relationship_graph(
        {
            "a": {"Authentication Service", "JWT"},
            "b": {"Authentication Service"},
            "c": {"Invoice Export"},
        }
    )
    assert graph["a"] == {"b"}
    assert graph["b"] == {"a"}
    assert graph["c"] == set()


def test_each_passage_lies_under_its_own_heading():
    from kb.understanding import sections
    body = ("Retry policy\n\n" + "intro " * 60 + "\n\n## Limits\n\n" + "five attempts " * 30 + "\n\n```\n# not a heading\n```\n\n"
            "## Quiet hours\n\n" + "no sms at night " * 30)
    art = IngestionArtifact(artifact_id="p", filename="p.txt", source="confluence", content=body.encode(), declared_content_type="text/plain")
    chunks = chunk_document(art, DocType.CONFLUENCE_PAGE)
    under = sections(chunks)
    got = [under.get(c.chunk_id) for c in chunks]
    assert got[0] is None and "Limits" in got and got[-1] == "Quiet hours"
    assert under[next(c.chunk_id for c in chunks if "five attempts" in c.text)] == "Limits"
