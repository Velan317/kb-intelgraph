"""locate(): commits, pull requests and tickets with reasons, link-following, access list, filler and rarity."""
from intelgraph import query
from intelgraph.locate import locate, terms
from intelgraph.store import Store


def graph(tmp_path):
    s = Store(tmp_path / "g.db")
    s.add_node("repo:ra", "repo", "ra", acl="code:ra")
    s.add_node("file:ra:know.py", "file", "know.py", text="know.py", acl="code:ra", repo="ra", source_file="know.py")
    s.add_node("git:ra:aaa", "commit", "Knowledge: read uploaded files by conversation", text="Knowledge: read uploaded files by conversation\nORB-7",
               acl="code:ra", repo="ra", author="Dev One", date="2026-11-02T10:00:00+00:00")
    s.add_node("git:ra:bbb", "commit", "Fix typo", text="Fix typo", acl="code:ra", repo="ra", date="2026-11-03T10:00:00+00:00")
    s.add_node("pr:ra:4", "pr", "#4 uploaded-file-knowledge", text="uploaded-file-knowledge", acl="code:ra", repo="ra",
               updated="2026-11-04T10:00:00Z", state="merged", url="https://example.invalid/pr/4")
    s.add_node("jira:ORB-7", "story", "Open ticket about spreadsheets", text="Open ticket about spreadsheets", acl="jira:ORB", key="ORB-7", status="Done")
    s.add_node("jira:SEC-1", "story", "Zebra hidden ticket", text="Zebra hidden ticket", acl="jira:SEC", key="SEC-1")
    s.add_node("conf:1", "page", "Spreadsheet design", text="Spreadsheet design", acl="confluence:OPEN", page_id="1")
    s.add_node("conf:2", "page", "Zebra secret page", text="Zebra secret page", acl="confluence:SECR", page_id="2")
    s.add_edge("git:ra:aaa", "file:ra:know.py", "touches")
    s.add_edge("git:ra:aaa", "jira:ORB-7", "mentions")
    s.add_edge("git:ra:aaa", "jira:SEC-1", "mentions")
    s.add_edge("pr:ra:4", "git:ra:aaa", "includes")
    s.add_edge("conf:1", "jira:ORB-7", "specifies")
    s.add_edge("conf:2", "jira:SEC-1", "specifies")
    s.commit()
    return s


def test_commit_match_leads_to_ticket_files_and_page(tmp_path):
    r = locate(graph(tmp_path), "uploaded files conversation")
    c = r["changes"][0]
    assert c["id"] == "git:ra:aaa" and c["kind"] == "commit" and c["repo"] == "ra" and c["author"] == "Dev One"
    assert "ORB-7" in c["tickets"] and c["files"] == ["know.py"] and c["date"].startswith("2026-11-02")
    assert {x["id"] for x in r["changes"]} >= {"pr:ra:4"}  # one link from the commit
    assert [x["file"] for x in r["code"]] == ["know.py"] and "touches this" in r["code"][0]["why"][0]
    assert r["issues"][0]["key"] == "ORB-7" and r["issues"][0]["status"] == "Done" and "mentions" in r["issues"][0]["why"][0]
    assert any("via" in w for w in r["pages"][0]["why"]) and r["pages"][0]["page_id"] == "1"  # commit -> ticket -> page
    assert "Fix typo" not in [x["label"] for x in r["changes"]]


def test_ticket_match_leads_to_its_commits(tmp_path):
    r = locate(graph(tmp_path), "spreadsheets")
    assert r["issues"][0]["key"] == "ORB-7"
    assert r["changes"][0]["id"] == "git:ra:aaa"
    assert r["changes"][0]["why"][0] == "this mentions jira:ORB-7 [EXTRACTED]"


def test_hidden_ticket_and_page_never_appear_or_lead_anywhere(tmp_path):
    s = graph(tmp_path)
    token = query.ALLOW.set(("code:", "jira:ORB", "confluence:OPEN"))
    try:
        r = locate(s, "zebra uploaded files")
    finally:
        query.ALLOW.reset(token)
    text = str(r)
    assert "Zebra" not in text and "SEC-1" not in text and "conf:2" not in text
    assert [c["tickets"] for c in r["changes"] if c["id"] == "git:ra:aaa"] == [["ORB-7"]]  # the commit shows, its hidden ticket is not named


def test_filler_words_are_ignored_and_rare_words_win(tmp_path):
    q = "i want to add a upload feature my requirement agent"
    assert terms(q) == ["upload", "requirement", "agent"]
    s = Store(tmp_path / "g.db")
    for i in range(300):
        s.add_node(f"conf:{i}", "page", f"Add Thing{i} Feature", text=f"Add Thing{i} Feature", acl="confluence:X", page_id=str(i))
    s.add_node("conf:900", "page", "Requirement agent upload handling", text="Requirement agent upload handling", acl="confluence:X", page_id="900")
    s.add_node("git:r:1", "commit", "Knowledge: read uploaded files for the requirement agent", acl="code:r", repo="r", date="2026-01-01")
    s.commit()
    r = locate(s, q)
    assert r["pages"][0]["page_id"] == "900" and r["changes"][0]["id"] == "git:r:1"
    assert not any("Thing" in p["label"] for p in r["pages"])


def test_old_shape_kept(tmp_path):
    r = locate(graph(tmp_path), "uploaded")
    assert set(r) == {"terms", "pages", "issues", "code", "changes"}
    assert locate(graph(tmp_path), "add a feature") == {"terms": [], "pages": [], "issues": [], "code": [], "changes": []}
