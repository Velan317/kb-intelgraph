"""Auto-update and accuracy features: pinned versions, guard, feedback, PR check/impact, eval, sync."""
import json
import subprocess
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import HTTPServer
from pathlib import Path

import pytest

from intelgraph import build as builder
from intelgraph import ci, confluence, jira, link, query
from intelgraph.cli import main
from intelgraph.evaluate import run as evaluate
from intelgraph.store import Store
from intelgraph.api import App
from intelgraph.ui import View, make_handler

LEDGER_V1 = "def post_entry(order_id, amount):\n    return (order_id, amount)\n"
LEDGER_V2 = LEDGER_V1 + "\n\ndef reverse_entry(order_id, amount):\n    return post_entry(order_id, -amount)\n"
EXPORT = '''"""Invoice CSV export."""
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
'''
REFUND = '''from kitlib.ledger import post_entry


def issue_refund(order, amount):
    return post_entry(order.id, -amount)


def refund_total(orders):
    return sum(o.total for o in orders)


def refund_reason(order):
    return order.reason
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


def make_repos(root: Path) -> tuple[Path, Path]:
    kit = root / "kit"
    (kit / "src" / "kitlib").mkdir(parents=True)
    (kit / "pyproject.toml").write_text('[project]\nname = "kitlib"\nversion = "2.0.0"\n')
    (kit / "src" / "kitlib" / "__init__.py").write_text("")
    (kit / "src" / "kitlib" / "ledger.py").write_text(LEDGER_V2)
    pay = root / "payments"
    (pay / "payments").mkdir(parents=True)
    (pay / "wheels").mkdir()
    (pay / "pyproject.toml").write_text('[project]\nname = "payments"\nversion = "0.1.0"\ndependencies = ["kitlib==1.0.0"]\n')
    with zipfile.ZipFile(pay / "wheels" / "kitlib-1.0.0-py3-none-any.whl", "w") as z:
        z.writestr("kitlib/__init__.py", "")
        z.writestr("kitlib/ledger.py", LEDGER_V1)
        z.writestr("kitlib-1.0.0.dist-info/METADATA", "Name: kitlib\nVersion: 1.0.0\n")
    (pay / "payments" / "refunds.py").write_text(REFUND)
    (pay / "payments" / "export.py").write_text(EXPORT)
    git(pay, "init", "-q", "-b", "main")
    git(pay, "add", ".")
    git(pay, "commit", "-qm", "initial")
    return kit, pay


ISSUES = [{"key": "PAY-7", "fields": {"summary": "Invoice CSV export", "issuetype": {"name": "Epic"},
                                      "status": {"name": "To Do"}, "description": "Export invoices as CSV rows: invoice rows, write csv."}}]


@pytest.fixture()
def env(tmp_path):
    kit, pay = make_repos(tmp_path)
    (tmp_path / "issues.json").write_text(json.dumps(ISSUES))
    db = tmp_path / "data" / "graph.db"
    assert main(["--db", str(db), "build", "--repo", str(kit), "--repo", str(pay),
                 "--jira-json", str(tmp_path / "issues.json")]) == 0
    return {"root": tmp_path, "kit": kit, "pay": pay, "db": db}


def test_pinned_version_resolution(env):
    s = Store(env["db"])
    assert s.node("repo:kit@1.0.0")["attrs"]["pinned"]
    pay_imports = [e["dst"] for e in s.edges() if e["src"].startswith("code:payments:") and e["dst"].startswith("module:")]
    assert "module:kit@1.0.0:kitlib_ledger" in pay_imports, "payments imports the version it pins"
    v2 = next(n["id"] for n in s.nodes(kind="function") if n["id"].startswith("code:kit:") and "post_entry" in n["label"])
    v1 = next(n["id"] for n in s.nodes(kind="function") if n["id"].startswith("code:kit@1.0.0:") and "post_entry" in n["label"])
    assert "payments" not in query.impact(s, v2)["repos"], "the unreleased 2.0 source does not reach payments"
    assert "payments" in query.impact(s, v1)["repos"]
    assert not [f for f in s.nodes(kind="feature") if "@" in f["id"]], "pinned snapshots never become features"
    assert any("pins kitlib==1.0.0" in n for n in json.loads(s.get_meta("notes")))
    s.close()


def test_feedback_survives_rebuild(env):
    s = Store(env["db"])
    inferred = [e for e in s.edges(src="feature:PAY-7", rel="implemented_by") if e["prov"] == "INFERRED"]
    assert inferred, "the epic is matched to the export code by its wording"
    target = inferred[0]["dst"]
    link.record_feedback(s, "feature:PAY-7", target, "implemented_by", "reject", "tester")
    s.close()
    assert main(["--db", str(env["db"]), "build", "--repo", str(env["kit"]), "--repo", str(env["pay"])]) == 0
    s = Store(env["db"])
    assert not s.edges(src="feature:PAY-7", dst=target, rel="implemented_by"), "a rejected link stays gone"
    link.record_feedback(s, "feature:PAY-7", target, "implemented_by", "confirm", "tester")
    e = s.edges(src="feature:PAY-7", dst=target, rel="implemented_by")[0]
    assert e["prov"] == "EXTRACTED" and e["evidence"].startswith("confirmed by tester")
    s.close()


def test_guard_keeps_last_good_graph(env, tmp_path):
    broken = tmp_path / "elsewhere" / "payments"
    broken.mkdir(parents=True)
    (broken / "README.md").write_text("checkout failed\n")
    before = env["db"].read_bytes()
    with pytest.raises(builder.GuardError):
        a = main.__globals__["parser"]().parse_args(["build", "--repo", str(broken)])
        builder.guarded(env["db"], a, max_drop=0.3, min_nodes=1)
    assert env["db"].read_bytes() == before and not env["db"].with_suffix(".building.db").exists()


def test_pr_check():
    assert ci.pr_check("PAY-12: refunds", "x")[0]
    assert ci.pr_check("refunds", "feature/pay-12-refunds")[0], "branch keys are matched case-insensitively"
    assert not ci.pr_check("Fix UTF-8 bug", "fix/utf", {"PAY"})[0]
    assert main(["pr-check", "--title", "no key here", "--branch", "main"]) == 1


def test_pr_impact(env):
    pay = env["pay"]
    git(pay, "checkout", "-q", "-b", "feature/PAY-7-export")
    (pay / "payments" / "export.py").write_text(EXPORT + "\n\ndef export_header():\n    return ['id']\n")
    git(pay, "commit", "-qam", "PAY-7 header")
    assert main(["--db", str(env["db"]), "build", "--repo", str(pay)]) == 0
    s = Store(env["db"])
    md = ci.pr_impact(s, pay, "payments", "main")
    assert md.startswith(ci.MARKER) and "1 file changed" in md
    assert "Features touched" in md and "PAY-7" in md
    s.close()


def test_eval_gold(env, tmp_path):
    gold = {"checks": [
        {"id": "imports-pinned", "edge": {"src": "file:payments:payments/refunds.py", "dst": "file:kit@1.0.0:kitlib/ledger.py"}, "expect": True},
        {"id": "not-current-kit", "edge": {"src": "file:payments:payments/refunds.py", "dst": "file:kit:src/kitlib/ledger.py"}, "expect": False},
        {"id": "pinned-impact", "impact": "file:kit@1.0.0:kitlib/ledger.py", "includes_repos": ["payments"]},
        {"id": "wrong-on-purpose", "feature_link": {"feature": "feature:PAY-7", "file": "file:payments:payments/refunds.py"}, "expect": True},
    ]}
    (tmp_path / "gold.json").write_text(json.dumps(gold))
    s = Store(env["db"])
    r = evaluate(s, tmp_path / "gold.json")
    s.close()
    assert r["passed"] == 3 and [f["id"] for f in r["failures"]] == ["wrong-on-purpose"]
    assert main(["--db", str(env["db"]), "eval", str(tmp_path / "gold.json")]) == 1


def test_incremental_queries(monkeypatch):
    assert jira.since_jql("project = PAY", "2026-11-19T10:15:00+00:00") == '(project = PAY) AND updated >= "2026/11/19 10:15"'
    pages = [{"id": str(i), "title": f"p{i}", "version": {"createdAt": t}} for i, t in
             enumerate(["2026-11-19T09:00:00Z", "2026-11-18T09:00:00Z", "2026-10-01T09:00:00Z"])]
    calls = []

    def fake(url, params=None, retries=3):
        calls.append(url)
        return {"results": [{"id": "1"}]} if url.endswith("/spaces") else {"results": pages, "_links": {"next": "/wiki/next"}}
    monkeypatch.setattr(confluence, "get_json", fake)
    got = confluence.fetch("https://x.atlassian.net", "ENG", since="2026-11-01T00:00:00Z")
    assert [p["id"] for p in got] == ["0", "1"] and len(calls) == 2, "stops paging at the first older page"


def test_ui_feedback_endpoint(env):
    s = Store(env["db"])
    target = next(e["dst"] for e in s.edges(src="feature:PAY-7", rel="implemented_by"))
    httpd = HTTPServer(("127.0.0.1", 0), make_handler(App(env["db"], store=s)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/api/feedback"
    body = json.dumps({"src": "feature:PAY-7", "dst": target, "rel": "implemented_by", "verdict": "reject"}).encode()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:  # no custom header: a cross-site form could send this
            urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}))
        assert e.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, body, {"X-Intelgraph": "1", "Origin": "https://evil.example"}))
        assert e.value.code == 403
        ok = urllib.request.urlopen(urllib.request.Request(url, body, {"X-Intelgraph": "1", "Content-Type": "application/json"}))
        assert json.loads(ok.read()) == {"ok": True}
        assert s.feedback()[0]["verdict"] == "reject"
        assert not s.edges(src="feature:PAY-7", dst=target, rel="implemented_by")
    finally:
        httpd.shutdown()
        s.close()


def test_embedding_matcher(env, monkeypatch):
    s = Store(env["db"])

    def fake_embed(texts):  # "export"-ish texts point one way, everything else the other
        return [[1.0, 0.0] if ("export" in t.lower() or "csv" in t.lower()) else [0.0, 1.0] for t in texts]
    monkeypatch.setattr(link, "embedder", lambda: fake_embed)
    link.run(s, {"PAY"})
    links = [e for e in s.edges(src="feature:PAY-7", rel="implemented_by") if e["prov"] == "INFERRED"]
    assert links and all(e["evidence"].startswith("embedding similarity") for e in links)
    assert all("export" in s.node(e["dst"])["label"] for e in links)
    s.close()


def test_audit_scores_and_fills_imports(tmp_path):
    kit, pay = make_repos(tmp_path)
    (pay / "payments" / "report.py").write_text(
        "from payments.export import export_invoices\n\n\ndef monthly(invs):\n"
        "    from payments import refunds  # lazy: inside a function\n    return export_invoices(invs), refunds\n")
    db = tmp_path / "g.db"
    assert main(["--db", str(db), "build", "--repo", str(pay)]) == 0
    s = Store(db)
    acc = json.loads(s.get_meta("audit"))
    assert acc["precision"] == 1.0 and acc["files_in_graph"] == acc["files_on_disk"]
    filled = [e for e in s.edges(rel="imports_from") if e["evidence"] == "python ast"]
    v = View(s)
    assert "file:payments:payments/refunds.py" in v.adj["file:payments:payments/report.py"], \
        "the import inside a function is on the map, whoever found it"
    assert acc["filled_from_ast"] == len(filled)
    rep = __import__("intelgraph.audit", fromlist=["report"]).report(s)
    assert rep["import_links"]["recall"] is not None and rep["reviewed_inferred_links"]["precision"] is None
    s.close()


def _two_repo_store(tmp_path):
    s = Store(tmp_path / "scoped.db")
    for r in ("alpha", "beta", "beta@1.0"):
        s.add_node(f"repo:{r}", "repo", r, pinned="@" in r)
        for f in ("main.py", "util.py"):
            s.add_node(f"file:{r}:{f}", "file", f, source_file=f, repo=r)
    s.add_node("jira:A-1", "story", "alpha ticket widget", key="A-1")
    s.add_node("jira:B-1", "story", "beta ticket widget", key="B-1")
    s.add_edge("file:alpha:main.py", "file:alpha:util.py", "imports_from")
    s.add_edge("file:alpha:main.py", "file:beta:util.py", "imports_from")  # cross-repo
    s.add_edge("jira:A-1", "file:alpha:main.py", "implemented_by")
    s.add_edge("jira:B-1", "file:beta:main.py", "implemented_by")
    return s


def test_ui_one_graph_per_repository(tmp_path):
    from intelgraph.ui import View
    s = _two_repo_store(tmp_path)
    v = View(s)
    whole = v.graph()
    assert set(whole) >= {"edges_within_file", "edges_unplaced"} and "repo" not in whole
    assert v.repos() == [{"name": "alpha", "nodes": 2, "pinned": False}, {"name": "beta", "nodes": 2, "pinned": False},
                         {"name": "beta@1.0", "nodes": 2, "pinned": True}]
    g = v.graph("alpha")
    ids = {n["id"] for n in g["nodes"]}
    assert ids == {"repo:alpha", "file:alpha:main.py", "file:alpha:util.py", "jira:A-1", "repo:beta"}
    assert all(l["source"] in ids and l["target"] in ids for l in g["links"])
    fold = next(l for l in g["links"] if l["target"] == "repo:beta")  # the cross-repo import ends at beta's node
    assert fold["source"] == "file:alpha:main.py" and fold["cross"] and fold["rels"] == ["imports_from"]
    assert g["counts"]["file"] == 2 and "edges_within_file" not in g and g["edges_underlying"] == 3
    assert whole["edges_underlying"] == v.graph()["edges_underlying"]  # unscoped unchanged by scoped calls
    bad = v.graph("nope")
    assert bad["nodes"] == [] and "nope" in bad["detail"]
    r = v.search("widget", "alpha")
    assert [x["id"] for x in r["results"]] == ["jira:A-1"] and r["other"] == 1
    assert len(v.search("widget")) == 2
    assert v.path("jira:A-1", "file:alpha:util.py", "alpha") and not v.path("jira:A-1", "jira:B-1", "alpha")
    info = v.node("file:alpha:main.py", "alpha")
    assert info["outside"] == 1 and "file:beta:util.py" not in json.dumps(info["neighbours"])
    s.close()


def test_ui_repo_graph_includes_jira_issues_of_its_features(tmp_path):
    from intelgraph.ui import View
    s = _two_repo_store(tmp_path)
    s.add_node("feature:pay", "feature", "Payments")
    s.add_node("jira:E-1", "story", "epic issue", key="E-1")
    s.add_node("jira:E-2", "story", "unrelated issue", key="E-2")
    s.add_node("page:p", "page", "Some page")
    s.add_edge("feature:pay", "file:alpha:main.py", "implemented_by")
    s.add_edge("jira:E-1", "feature:pay", "belongs_to")
    s.add_node("jira:E-3", "story", "child of the epic", key="E-3")
    s.add_edge("jira:E-3", "jira:E-1", "child_of")
    s.add_edge("page:p", "jira:E-1", "mentions")  # chaining stops: the page is not pulled in
    v = View(s)
    g = v.graph("alpha")
    ids = {n["id"] for n in g["nodes"]}
    assert {"jira:E-1", "jira:E-3"} <= ids and "jira:E-2" not in ids and "page:p" not in ids
    assert any({l["source"], l["target"]} == {"jira:E-1", "feature:pay"} for l in g["links"])
    assert next(r for r in v.repos() if r["name"] == "alpha")["nodes"] == 2  # counts by repo, unchanged
