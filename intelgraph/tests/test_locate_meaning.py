"""Search by meaning: vectors at build time, nearest nodes as extra seeds at lookup time. A fake bag-of-concepts embedder
stands in for the model (no download in the default run)."""
import re

import pytest

from intelgraph import embed, query
from intelgraph.locate import locate
from intelgraph.store import Store

CONCEPTS = [{"upload", "uploaded", "attachment", "ingest", "files", "file", "sent"}, {"payment", "invoice"},
            {"retry", "backoff"}, {"zebra", "stripes"}, {"typo", "fix"}, {"alpha"}, {"beta"}, {"gamma"}]
SEEN: list[str] = []


def fake(texts, query=False):
    SEEN.extend(texts)
    out = []
    for t in texts:
        words = re.findall(r"[a-z]+", t.lower())
        out.append([float(sum(w in c for w in words)) for c in CONCEPTS])
    return out


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    SEEN.clear()
    monkeypatch.setattr(embed, "meaning_embedder", lambda download=False: fake)


def graph(tmp_path):
    s = Store(tmp_path / "g.db")
    s.add_node("code:r:ingest", "function", "ingest_attachment()", text="ingest_attachment()", acl="code:r", repo="r", source_file="k.py", line=3)
    s.add_node("git:r:aaa", "commit", "Knowledge: read files sent with a conversation", text="Knowledge: read files sent with a conversation\n\nSECRETBODY\nmore",
               acl="code:r", repo="r", date="2026-11-02T10:00:00+00:00")
    s.add_node("git:r:bbb", "commit", "Fix typo", text="Fix typo", acl="code:r", repo="r", date="2026-11-03T10:00:00+00:00")
    s.add_node("code:r:retry", "function", "retry_backoff()", text="retry_backoff()", acl="code:r", repo="r", source_file="r.py", line=1)
    s.add_node("code:r:mixed", "function", "ingest_alpha_beta_gamma_typo()", text="x", acl="code:r", repo="r", source_file="m.py", line=1)
    s.add_node("conf:1", "page", "Zebra stripes", text="Zebra stripes\nBODYSECRET upload", acl="confluence:OPEN", page_id="1")
    s.add_node("jira:SEC-1", "story", "Zebra upload hidden", text="Zebra upload hidden", acl="jira:SEC", key="SEC-1")
    s.add_node("jira:STUB", "issue", "STUB", stub=True)
    s.commit()
    return s


def test_build_writes_vectors_and_metadata(tmp_path):
    s = graph(tmp_path)
    r = embed.build_vectors(s, fake)
    assert r == {"model": embed.MODEL, "embedded": 7, "kept": 0, "removed": 0, "total": 7}  # stub is not embedded
    assert len(s.vector_hashes()) == 7 and s.get_meta("vec_model") == embed.MODEL and s.get_meta("vec_dim") == str(len(CONCEPTS))
    assert "function ingest attachment" in SEEN and not any("SECRETBODY" in t for t in SEEN if "files sent" not in t)


def test_titles_only_nothing_but_title_or_first_body_line_is_embedded(tmp_path):
    embed.build_vectors(graph(tmp_path), fake)
    assert not any("BODYSECRET" in t for t in SEEN)
    assert "Zebra stripes" in SEEN and "Knowledge: read files sent with a conversation. SECRETBODY" in SEEN


def test_incremental_embeds_only_changed_and_drops_deleted(tmp_path):
    s = graph(tmp_path)
    embed.build_vectors(s, fake)
    stamp = s.get_meta("vec_stamp")
    SEEN.clear()
    assert embed.build_vectors(s, fake)["embedded"] == 0 and not SEEN and s.get_meta("vec_stamp") == stamp
    s.add_node("git:r:bbb", "commit", "Fix the typo again", text="Fix the typo again", acl="code:r", repo="r")
    s.delete_node("code:r:retry")
    r = embed.build_vectors(s, fake)
    assert (r["embedded"], r["removed"], r["kept"]) == (1, 1, 5) and SEEN == ["Fix the typo again"]
    assert "code:r:retry" not in s.vector_hashes() and s.get_meta("vec_stamp") != stamp


def test_no_embedder_skips_without_error(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "meaning_embedder", lambda download=False: None)
    assert "skipped" in embed.build_vectors(graph(tmp_path))


def test_request_finds_code_and_commit_that_share_no_word(tmp_path):
    s = graph(tmp_path)
    embed.build_vectors(s, fake)
    q = "i want to add a upload feature to my requirement agent"
    r = locate(s, q)
    assert [c["label"] for c in r["code"]][:1] == ["ingest_attachment()"]
    assert r["changes"][0]["label"] == "Knowledge: read files sent with a conversation"
    assert r["code"][0]["why"] == ["close in meaning (1.00)"] and "Fix typo" not in str(r["changes"])


def test_floor_rejects_unrelated_and_weak_neighbours(tmp_path):
    s = graph(tmp_path)
    embed.build_vectors(s, fake)
    ids = {x["id"] for x in locate(s, "upload")["code"]}
    assert "code:r:retry" not in ids and "code:r:mixed" not in ids  # cosine 0 and ~0.45


def test_hidden_nodes_never_surface(tmp_path):
    s = graph(tmp_path)
    embed.build_vectors(s, fake)
    token = query.ALLOW.set(("code:", "confluence:OPEN"))
    try:
        r = locate(s, "upload")
    finally:
        query.ALLOW.reset(token)
    assert "SEC-1" not in str(r) and r["issues"] == []


def test_no_vectors_or_other_model_or_no_embedder_is_word_only(tmp_path, monkeypatch):
    s = graph(tmp_path)
    word_only = locate(s, "upload")  # no vectors yet
    assert word_only["code"] == [] and word_only["changes"] == []
    embed.build_vectors(s, fake)
    assert locate(s, "upload")["code"]
    s.set_meta("vec_model", "some/other-model")
    assert locate(s, "upload") == word_only
    s.set_meta("vec_model", embed.MODEL)
    monkeypatch.setattr(embed, "meaning_embedder", lambda download=False: None)
    assert locate(s, "upload") == word_only


def test_matrix_loaded_once_and_reloaded_when_graph_version_changes(tmp_path, monkeypatch):
    s = graph(tmp_path)
    embed.build_vectors(s, fake)
    loads = []
    real = s.all_vectors
    monkeypatch.setattr(s, "all_vectors", lambda: loads.append(1) or real())
    for _ in range(3):
        locate(s, "upload")
    assert len(loads) == 1
    s.add_node("code:r:new", "function", "send_file()", text="send_file()", acl="code:r", repo="r", source_file="n.py", line=1)
    embed.build_vectors(s, fake)
    assert "code:r:new" in {x["id"] for x in locate(s, "upload")["code"]} and len(loads) == 2
