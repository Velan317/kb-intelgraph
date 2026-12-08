"""Mapping defects: commits touching un-indexed files, and overview pages leaking code across features."""
from intelgraph import gitlog, link
from intelgraph.store import Store
from tests.test_automation import git


def test_commit_touching_unindexed_existing_file_keeps_touches(tmp_path):
    repo = tmp_path / "r"
    (repo / "ops").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "ops" / "alerts.yaml").write_text("a: 1\n")
    (repo / "gone.yaml").write_text("b: 1\n")
    (repo / "logo.bin").write_bytes(b"\x00\x01binary")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "KAN-1 alert")
    git(repo, "rm", "-q", "gone.yaml")
    git(repo, "commit", "-qm", "KAN-2 drop")
    s = Store(tmp_path / "g.db")
    gitlog.load(s, gitlog.read(repo), "r", {"KAN"})
    n = s.node("file:r:ops/alerts.yaml")
    assert n["kind"] == "file" and n["attrs"]["repo"] == "r" and n["attrs"]["source_file"] == "ops/alerts.yaml"
    assert [e["dst"] for e in s.edges(rel="touches") if e["dst"] == "file:r:ops/alerts.yaml"]
    assert s.node("file:r:gone.yaml") is None and s.node("file:r:logo.bin") is None


def test_overview_page_does_not_pass_code_to_features(tmp_path):
    s = Store(tmp_path / "g.db")
    for k in ("E1", "E2"):
        s.add_node(f"jira:{k}", "epic", k, key=k)
        s.add_node(f"jira:{k}-T", "story", "t", key=f"{k}-T")
        s.add_edge(f"jira:{k}-T", f"jira:{k}", "child_of")
        s.add_node(f"file:r:{k}.py", "file", f"{k}.py", repo="r")
    s.add_node("conf:ov", "page", "Overview")
    s.add_node("conf:one", "page", "One")
    for f in ("E1", "E2"):
        s.add_edge("conf:ov", f"file:r:{f}.py", "names_code")
    s.add_edge("conf:one", "file:r:E1.py", "names_code")
    for t in ("E1-T", "E2-T"):
        s.add_edge("conf:ov", f"jira:{t}", "specifies")
    s.add_edge("conf:one", "jira:E1-T", "specifies")
    link._epic_features(s)
    got = lambda k: {e["dst"] for e in s.edges(src=f"feature:{k}", rel="implemented_by")}
    assert got("E1") == {"file:r:E1.py"} and got("E2") == set()


def test_access_entry_does_not_admit_a_longer_sibling():
    from intelgraph import query
    tok = query.ALLOW.set(("jira:PAY", "code:"))
    try:
        assert query.allowed({"acl": "jira:PAY"}) and query.allowed({"acl": "code:r1"})
        assert not query.allowed({"acl": "jira:PAYX"})
    finally:
        query.ALLOW.reset(tok)
