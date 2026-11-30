"""End-to-end: a tiny repo with git history + Jira and Confluence exports, through real Graphify."""
import json
import subprocess
from pathlib import Path

import pytest

from intelgraph import cards, confluence, generate, gitlog, jira, query
from intelgraph.cli import main
from intelgraph.store import Store

REFUND = '''"""Refund processing."""
from kitlib.ledger import post_entry


def validate_refund(amount, order):
    # WHY: refunds above the order total are fraud signals, see PAY-2
    return 0 < amount <= order.total


def issue_refund(amount, order, ledger):
    if not validate_refund(amount, order):
        raise ValueError("bad refund")
    ledger.post(order.id, -amount)
    notify_customer(order)
    return order.id


def notify_customer(order):
    return f"refund for {order.id}"


def refund_report(orders):
    return [issue_refund(o.total, o, None) for o in orders]
'''

EXPORT = '''"""CSV export of invoices."""
import csv
import io


def invoice_rows(invoices):
    return [[i.id, i.customer, i.amount] for i in invoices]


def write_csv(rows):
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue()


def export_invoices(invoices):
    return write_csv(invoice_rows(invoices))


def export_header():
    return ["id", "customer", "amount"]


def export_filename(month):
    return f"invoices-{month}.csv"
'''

ISSUES = [
    {"key": "PAY-1", "fields": {"summary": "Customer refunds", "issuetype": {"name": "Epic"},
                                "status": {"name": "In Progress"},
                                "description": {"type": "doc", "content": [{"type": "paragraph", "content": [
                                    {"type": "text", "text": "Let support issue refunds against an order."}]}]}}},
    {"key": "PAY-2", "fields": {"summary": "Validate refund amount", "issuetype": {"name": "Story"},
                                "status": {"name": "Done"}, "parent": {"key": "PAY-1"}}},
    {"key": "PAY-3", "fields": {"summary": "Email customer on refund", "issuetype": {"name": "Story"},
                                "status": {"name": "To Do"}, "parent": {"key": "PAY-1"},
                                "issuelinks": [{"type": {"outward": "blocks"}, "outwardIssue": {"key": "PAY-2"}}]}},
]

PAGES = [{"id": "100", "title": "Refunds design", "spaceKey": "ENG",
          "body": {"storage": {"value": '<p>Refund flow.</p><ac:structured-macro ac:name="jira">'
                                        '<ac:parameter ac:name="key">PAY-1</ac:parameter></ac:structured-macro>'
                                        '<p>See <a href="https://x.atlassian.net/browse/PAY-3">ticket</a>. UTF-8 only.</p>'}}}]


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("ig")
    repo = root / "payments"
    (repo / "payments").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "payments" / "refunds.py").write_text(REFUND)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "PAY-2 validate refund amounts")
    (repo / "payments" / "export.py").write_text(EXPORT)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add invoice CSV export")
    kit = root / "kit"
    (kit / "src" / "kitlib").mkdir(parents=True)
    (kit / "src" / "kitlib" / "__init__.py").write_text("")
    (kit / "src" / "kitlib" / "ledger.py").write_text(
        "def post_entry(order_id, amount):\n    return (order_id, amount)\n\n\n"
        "def reverse_entry(order_id, amount):\n    return post_entry(order_id, -amount)\n")
    (root / "issues.json").write_text(json.dumps({"issues": ISSUES}))
    (root / "pages.json").write_text(json.dumps(PAGES))
    db = root / "graph.db"
    assert main(["--db", str(db), "build", "--repo", str(repo), "--repo", str(kit), "--jira-json", str(root / "issues.json"),
                 "--confluence-json", str(root / "pages.json")]) == 0
    assert not (repo / "graphify-out").exists(), "the target repo must not be modified"
    store = Store(db)
    yield store
    store.close()


def test_sources_and_deterministic_links(built):
    s = built
    assert s.node("jira:PAY-1")["kind"] == "epic"
    assert s.edges(src="jira:PAY-2", dst="jira:PAY-1", rel="child_of")
    assert s.edges(src="jira:PAY-3", dst="jira:PAY-2", rel="blocks")
    assert {e["dst"] for e in s.edges(src="conf:100", rel="specifies")} == {"jira:PAY-1", "jira:PAY-3"}
    assert not s.node("jira:UTF-8"), "only known project keys become issues"
    commit = [e for e in s.edges(dst="jira:PAY-2", rel="mentions") if e["src"].startswith("git:")]
    assert commit and s.edges(src=commit[0]["src"], dst="file:payments:payments/refunds.py", rel="touches")
    assert any(e["src"].startswith("code:") for e in s.edges(dst="jira:PAY-2", rel="mentions")), "WHY comment"


def test_epic_feature_card(built):
    s = built
    f = s.node("feature:PAY-1")
    assert f and not f["attrs"]["draft"]
    links = s.edges(src="feature:PAY-1", rel="implemented_by")
    assert any(e["dst"] == "file:payments:payments/refunds.py" and e["prov"] == "EXTRACTED" for e in links)
    card = s.card("feature:PAY-1")
    assert "Refunds design" in card and "PAY-2 [Done]" in card and "payments/refunds.py" in card
    assert len(card) <= 600 * 4


def test_code_only_feature_and_draft(built):
    s = built
    drafts = [f for f in s.nodes(kind="feature") if f["attrs"].get("draft")]
    assert drafts, "export.py has no epic, so it must surface as a draft feature"
    fx = cards.facts(s, drafts[0]["id"])
    assert "payments/export.py" in fx["files"]
    d = generate.draft(s, drafts[0]["id"])
    assert d["epic"] and d["stories"] and d["page"]["body_markdown"].startswith("# ")
    assert all(story["evidence"][0].startswith("file:payments:") for story in d["stories"])
    assert "no Jira epic: derived from code only" in d["gaps"]


def test_draft_for_epic_skips_tracked_files(built):
    d = generate.draft(built, "feature:PAY-1")
    assert d["existing_epic"] == "PAY-1" and d["page"] is None
    assert ("payments/refunds.py", "PAY-2") in d["already_tracked"]
    assert all("refunds.py" not in st["summary"] for st in d["stories"])


def test_queries(built, monkeypatch):
    s = built
    fn = next(n for n in s.nodes(kind="function") if n["label"].startswith("validate_refund"))
    hops = query.path(s, "conf:100", fn["id"])
    assert hops and fn["id"] in (hops[-1]["dst"], hops[-1]["src"])
    assert "feature:PAY-1" in query.impact(s, fn["id"])["features"]
    assert "def validate_refund" in query.source(s, fn["id"])
    monkeypatch.setenv("INTELGRAPH_ALLOW", "code:")
    assert not query.allowed(s.node("conf:100")), "ACL hides Confluence when only code is allowed"
    assert query.path(s, "conf:100", fn["id"]) == []


def test_cross_repo_import(built):
    s = built
    assert s.edges(src="module:kitlib_ledger", dst="file:kit:src/kitlib/ledger.py", rel="defined_in")
    assert any(e["src"].startswith("code:payments:") for e in s.edges(dst="module:kitlib_ledger"))
    fn = next(n for n in s.nodes(kind="function") if n["id"].startswith("code:kit:") and "post_entry" in n["label"])
    hit = query.impact(s, fn["id"])
    assert "payments" in hit["repos"], "changing the kit must show the agent repo as impacted"
    assert "feature:PAY-1" in hit["features"]


def test_units():
    from intelgraph.code import module_key
    assert module_key("src/agent_kit/jobs.py") == "agent_kit_jobs"
    assert module_key("src/agent_kit/__init__.py") == "agent_kit"
    assert module_key("README.md") == ""
    assert gitlog.keys_in("PAY-12 fix, SHA-256, UTF-8", {"PAY"}) == {"PAY-12"}
    assert confluence.jira_refs('<a href="/browse/OPS-9">x</a>') == {"OPS-9"}
    assert query.clip("x" * 100, 5).endswith("tokens]")
    assert jira.adf_text({"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "hi"}]}]}) == "hi\n"


def test_ui_view_accounts_for_every_edge(built):
    from intelgraph.ui import View
    v = View(built)
    g = v.graph()
    total = built.db.execute("SELECT COUNT(*) FROM edges WHERE rel NOT IN ('contains','member_of','defined_in')").fetchone()[0]
    assert g["edges_underlying"] + g["edges_within_file"] + g["edges_unplaced"] == total
    assert g["edges_unplaced"] == 0
    link = v.adj["feature:PAY-1"]["file:payments:payments/refunds.py"]
    assert link["prov"] == "EXTRACTED" and "implemented_by" in link["detail"]
    cross = v.adj["file:payments:payments/refunds.py"].get("file:kit:src/kitlib/ledger.py")
    assert cross and cross["cross"], "cross-repo import is drawn as a cross-repo link"
    assert v.path("conf:100", "file:kit:src/kitlib/ledger.py")[-1] == "file:kit:src/kitlib/ledger.py"
    assert {"file:payments:payments/refunds.py"} <= set(v.impact("file:kit:src/kitlib/ledger.py")["files"])


def test_ui_http_is_localhost_only(built):
    import threading
    import urllib.error
    import urllib.request
    from http.server import HTTPServer
    from intelgraph.api import App
    from intelgraph.ui import make_handler
    httpd = HTTPServer(("127.0.0.1", 0), make_handler(App(built.path, store=built)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert b"intelgraph map" in urllib.request.urlopen(base + "/").read()
        assert urllib.request.urlopen(base + "/api/graph").status == 200
        req = urllib.request.Request(base + "/api/graph", headers={"Host": "evil.example"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 403
        body = urllib.request.urlopen(base + "/api/source?id=file:payments:../../etc/passwd").read()
        assert json.loads(body)["source"] == "", "unknown or traversal ids return no file content"
    finally:
        httpd.shutdown()
