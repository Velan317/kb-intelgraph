"""New sources and accuracy layers: PRs, CI, Gerrit, chat, dev panel, owners, stale specs, history,
JS/TS and Go imports with pins, Jedi call checks, runtime traces, review queue and tuning."""
import io
import json
import tarfile
from pathlib import Path

import pytest

from intelgraph import audit, calls, chat, cisources, github, history, jira, link, owners, stale
from intelgraph.cli import main
from intelgraph.store import Store
from tests.test_automation import EXPORT, ISSUES, git, make_repos


@pytest.fixture()
def g(tmp_path):
    kit, pay = make_repos(tmp_path)
    (pay / ".github").mkdir()
    (pay / ".github" / "CODEOWNERS").write_text("* @acme/platform\n/payments/export.py @alice @bob\n")
    (pay / "payments" / "report.py").write_text(
        "from payments.export import export_invoices\n\n\ndef monthly(invs):\n"
        "    from payments import refunds\n    return export_invoices(invs), refunds.refund_total(invs)\n")
    git(pay, "add", ".")
    git(pay, "commit", "-qm", "PAY-7 report and owners")
    (tmp_path / "issues.json").write_text(json.dumps(ISSUES))
    db = tmp_path / "g.db"
    assert main(["--db", str(db), "build", "--repo", str(kit), "--repo", str(pay), "--jira-json", str(tmp_path / "issues.json"),
                 "--check-calls"]) == 0
    return {"root": tmp_path, "kit": kit, "pay": pay, "db": db}


def test_owners_from_codeowners_and_git(g):
    s = Store(g["db"])
    f = s.node("file:payments:payments/export.py")["attrs"]
    assert f["owners"] == ["@alice", "@bob"] and f["contributors"][0][0] == "t"
    assert s.node("file:payments:payments/refunds.py")["attrs"]["owners"] == ["@acme/platform"]
    assert "Owners: @acme/platform" in s.card("feature:PAY-7")
    s.close()


def test_calls_checked_and_filled_by_jedi(g):
    s = Store(g["db"])
    acc = json.loads(s.get_meta("calls_audit:payments"))
    assert acc["jedi_links"] >= 3 and acc["precision_extracted"] in (None, 1.0)
    monthly = next(n["id"] for n in s.nodes(prefix="code:payments:") if n["label"].startswith("monthly"))
    targets = {s.node(e["dst"])["label"] for e in s.edges(src=monthly, rel="calls")}
    assert {"export_invoices()", "refund_total()"} <= targets, "calls through a lazy import are found"
    s.close()


def test_history_records_changes_and_cross_repo(g):
    pay = g["pay"]
    (pay / "payments" / "export.py").write_text(EXPORT + "\n\ndef export_header():\n    return ['id']\n")
    git(pay, "commit", "-qam", "header")
    assert main(["--db", str(g["db"]), "build", "--repo", str(pay)]) == 0
    s = Store(g["db"])
    c = history.changes(s, since="2000-01-01")
    assert any(r["a"].endswith("export_header") and r["op"] == "add" for r in c["rows"])
    assert any(x["from_repo"] == "payments" and x["to_repo"] == "kit@1.0.0" for x in
               history.changes(s, since="0000", limit=0)["cross_repo"]) is False, "baseline build logs no fake adds"
    s.close()


def test_stale_page_and_code_refs(g, tmp_path):
    page = {"id": "77", "title": "Invoice export spec", "spaceKey": "ENG", "version": {"createdAt": "2000-01-01T00:00:00Z"},
            "body": {"storage": {"value": '<p>See <ac:parameter ac:name="key">PAY-7</ac:parameter></p>'
                                          '<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA['
                                          'from payments.export import write_csv\nwrite_csv(rows)]]></ac:plain-text-body>'
                                          '</ac:structured-macro>'}}}
    (tmp_path / "pages.json").write_text(json.dumps([page]))
    stale.STALE_COMMITS = 1
    assert main(["--db", str(g["db"]), "build", "--confluence-json", str(tmp_path / "pages.json")]) == 0
    s = Store(g["db"])
    named = {e["dst"] for e in s.edges(src="conf:77", rel="names_code")}
    assert "file:payments:payments/export.py" in named and any(d.endswith("write_csv") for d in named)
    assert s.node("conf:77")["attrs"]["stale"]["commits_since_edit"] >= 1
    assert "may be stale" in s.card("feature:PAY-7")
    s.close()


def test_code_refs_in_markdown_pages():
    from intelgraph.confluence import code_refs
    md = "Rendering lives in `orbit/templates.py`.\n\n```python\nfrom payments.export import write_csv\nwrite_csv(rows)\n```\nPlain orbit/other.py is not code."
    got = code_refs(md)
    assert got["paths"] == ["orbit/templates.py", "payments/export.py"] and "write_csv" in got["names"]


def test_pr_ci_gerrit_chat_devpanel_loaders(g):
    s = Store(g["db"])
    sha = s.nodes(prefix="git:payments:")[0]["attrs"]["sha"]
    github.load(s, [{"number": 5, "title": "PAY-7 add header", "body": "why: finance asked", "state": "closed",
                     "merged_at": "2026-11-01T00:00:00Z", "user": {"login": "carol"}, "head": {"ref": "feature/PAY-7"},
                     "html_url": "https://github.com/acme/payments/pull/5", "updated_at": "2026-11-01T00:00:00Z",
                     "files": ["payments/export.py"], "commit_shas": [sha],
                     "review_comments": [{"id": 9, "body": "keep CSV headers stable", "path": "payments/export.py",
                                          "line": 3, "user": {"login": "dan"}}], "reviews": []}], "payments", {"PAY"})
    assert s.edges(src="pr:payments:5", dst="file:payments:payments/export.py", rel="touches")
    assert s.edges(src="pr:payments:5", dst="jira:PAY-7", rel="mentions")
    assert s.edges(src="review:payments:5:9", rel="comments_on")
    cisources.jenkins_load(s, [{"number": 3, "result": "FAILURE", "timestamp": 0, "url": "https://ci/x/3",
                                "changeSets": [{"items": [{"commitId": sha, "msg": "PAY-7 fix", "affectedPaths": ["payments/export.py"]}]}]}],
                           "payments/main", "payments", {"PAY"})
    assert s.edges(src="build:payments/main#3", rel="built") and s.edges(src="build:payments/main#3", rel="touches")
    cisources.gerrit_load(s, [{"_number": 11, "subject": "PAY-7 tidy", "project": "pay", "status": "MERGED",
                               "current_revision": sha, "revisions": {sha: {"files": {"payments/refunds.py": {}, "/COMMIT_MSG": {}}}},
                               "inline_comments": {"payments/refunds.py": [{"id": "c1", "message": "naming", "line": 2}]}}],
                          "payments", {"PAY"}, "https://gerrit")
    assert s.edges(src="change:payments:11", rel="touches") and s.edges(src="review:payments:g11:c1", rel="comments_on")
    kept = chat.load(s, [{"source": "slack", "channel": "C1", "id": "1.2", "at": "2026-11-01", "text": "We decided PAY-7 uses payments/export.py"},
                         {"source": "slack", "channel": "C1", "id": "1.3", "at": "2026-11-01", "text": "lunch?"}], {"PAY"})
    assert kept == 1 and s.node("msg:slack:C1:1.2")["attrs"]["decision"]
    assert jira.load_dev(s, "PAY-7", {"commits": [{"repo": "acme/payments", "url": "https://github.com/acme/payments", "sha": sha}],
                                      "prs": [{"repo": "acme/payments", "url": "https://github.com/acme/payments/pull/5"}]},
                         {"payments"}) == 2
    link.run(s, {"PAY"})
    ev = {e["evidence"] for e in s.edges(src="feature:PAY-7", rel="implemented_by")}
    assert any("dev panel" in e for e in ev) or any("pr:payments:5" in e for e in ev)
    s.close()


def test_review_queue_and_tuning(g):
    s = Store(g["db"])
    comms = [c["id"] for c in s.nodes(kind="community")]
    for i, c in enumerate(comms):  # a spread of inferred links to review
        s.add_edge("feature:PAY-7", c, "implemented_by", "INFERRED", round(0.3 + 0.6 * i / max(1, len(comms) - 1), 2), "terms: x")
    s.commit()
    q = link.review_queue(s, "sample", 50, seed=1)
    assert q and all(e["prov"] == "INFERRED" for e in q)
    for i, e in enumerate(q[:25]):
        link.record_feedback(s, e["src"], e["dst"], e["rel"], "confirm" if e["conf"] >= 0.5 else "reject", "t", mode="sample")
    t = link.tune(s, target=0.9, min_reviews=5)
    assert t and all("reviews" in v for v in t.values())
    rep = audit.report(s)
    assert rep["reviewed_inferred_links"]["random_sample"]["reviews"] == min(25, len(q))
    assert rep["reviewed_inferred_links"]["random_sample"]["interval_95"][0] <= rep["reviewed_inferred_links"]["random_sample"]["precision"]
    s.close()


def test_runtime_trace(g, tmp_path):
    pay = g["pay"]
    (pay / "run_it.py").write_text(f"import sys; sys.path[:0] = ['.', {str(g['kit'] / 'src')!r}]\nfrom payments import report\n"
                                   "report.monthly([])\n")
    out = tmp_path / "trace.json"
    import os
    cwd = os.getcwd()
    os.chdir(pay)
    try:
        assert calls.record(pay, out, [str(pay / "run_it.py")]) == 0
    finally:
        os.chdir(cwd)
    trace = json.loads(out.read_text())
    assert any(p[0] == "payments/report.py" and p[2] == "payments/export.py" for p in trace["pairs"])
    s = Store(g["db"])
    r = calls.load_trace(s, trace, "payments")
    assert r["observed_links"] >= 2 and r["unmapped_pairs"] >= 0
    s.close()


def _tgz(path: Path, files: dict) -> None:
    with tarfile.open(path, "w:gz") as t:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo("package/" + name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


def test_js_and_go_imports_with_pins(tmp_path):
    kit = tmp_path / "webkit"
    (kit / "src").mkdir(parents=True)
    (kit / "package.json").write_text('{"name": "@acme/kit", "version": "2.0.0"}')
    (kit / "src" / "ledger.ts").write_text("export function post(x: number) { return x; }\n")
    web = tmp_path / "web"
    (web / "src" / "util").mkdir(parents=True)
    (web / "package.json").write_text('{"name": "web", "version": "1.0.0", "dependencies": {"@acme/kit": "1.5.0"}}')
    _tgz(web / "acme-kit-1.5.0.tgz", {"package.json": '{"name": "@acme/kit"}', "src/ledger.ts": "export function post(x) { return x }\n"})
    (web / "src" / "util" / "money.ts").write_text("export function cents(x: number) { return x * 100; }\n")
    (web / "src" / "index.ts").write_text("import { cents } from './util/money';\nimport { post } from '@acme/kit/ledger';\n"
                                          "export function charge(a: number) { const m = require('./util/money'); return post(cents(a)); }\n")
    gokit = tmp_path / "gokit"
    (gokit / "audit").mkdir(parents=True)
    (gokit / "go.mod").write_text("module github.com/acme/kit\n\ngo 1.22\n")
    (gokit / "audit" / "log.go").write_text("package audit\n\nfunc Log() {}\n")
    gopay = tmp_path / "gopay"
    (gopay / "ledger").mkdir(parents=True)
    (gopay / "cmd").mkdir()
    (gopay / "go.mod").write_text("module github.com/acme/pay\n\ngo 1.22\n\nrequire github.com/acme/kit v1.4.0\n")
    (gopay / "ledger" / "ledger.go").write_text("package ledger\n\nfunc Post(a int) int { return a }\n")
    (gopay / "cmd" / "main.go").write_text('package main\n\nimport (\n\t"github.com/acme/pay/ledger"\n\tkit "github.com/acme/kit/audit"\n)\n\n'
                                           "func main() { ledger.Post(1); kit.Log() }\n")
    db = tmp_path / "g.db"
    args = ["--db", str(db), "build", "--no-check-calls"]
    for r in (kit, web, gokit, gopay):
        args += ["--repo", str(r)]
    assert main(args) == 0
    s = Store(db)
    assert s.node("repo:webkit@1.5.0")["attrs"]["pinned"], "the pinned npm tarball is loaded as its own version"
    edges = {(s.node(e["src"])["attrs"]["source_file"], e["dst"].split(":")[1], s.node(e["dst"])["attrs"]["source_file"])
             for e in s.edges(rel="imports_from") if e["src"].startswith("code:web:") and e["dst"].startswith("code:")}
    assert ("src/index.ts", "webkit@1.5.0", "src/ledger.ts") in edges, "web imports the 1.5.0 it pins, not kit source 2.0.0"
    assert ("src/index.ts", "web", "src/util/money.ts") in edges
    go = {(e["src"].split(":")[1], e["dst"].split(":")[1]) for e in s.edges(rel="imports_from") if e["src"].startswith("code:gopay:")}
    assert ("gopay", "gokit") in go, "Go import of another repo's module resolves to its package files"
    acc = audit.run(s)
    assert {"javascript", "go"} <= set(acc["by_language"])
    s.close()


def test_new_cross_repo_dependency_is_reported_and_alerted(tmp_path):
    from intelgraph import alerts
    kit, pay = make_repos(tmp_path)
    refunds = (pay / "payments" / "refunds.py").read_text()
    (pay / "payments" / "refunds.py").write_text(refunds.replace("from kitlib.ledger import post_entry\n", "").replace(
        "return post_entry(order.id, -amount)", "return (order.id, -amount)"))
    git(pay, "commit", "-qam", "no kit yet")
    db = tmp_path / "g.db"
    assert main(["--db", str(db), "build", "--repo", str(kit), "--repo", str(pay), "--no-check-calls"]) == 0
    (pay / "payments" / "refunds.py").write_text(refunds)
    git(pay, "commit", "-qam", "use the kit")
    s = Store(db)
    before = alerts.snapshot(s)
    s.close()
    assert main(["--db", str(db), "build", "--repo", str(pay), "--no-check-calls"]) == 0
    s = Store(db)
    c = history.changes(s, since="2000-01-01")
    new = [x for x in c["cross_repo"] if x["op"] == "add"]
    assert new and new[0]["from_repo"] == "payments" and new[0]["to_repo"] == "kit@1.0.0" and new[0]["links_before"] == 0
    hist_at = c["rows"][0]["at"]
    msgs = alerts.after_build(s, {"history": {"at": hist_at, "baseline": False}}, before)
    assert any("now depends on *kit@1.0.0*" in m for m in msgs)
    assert history.first_dependency(s, "payments", "kit@1.0.0") == hist_at
    s.close()


def test_remote_repo_maps_without_a_checkout(tmp_path):
    """A GitHub repo read through the API: files, symbols, alias imports, symbol uses, commits."""
    from intelgraph import remote
    files = {
        "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}  // comment',
        "src/lib/utils.ts": "export function cn(...a) { return a }\nexport const API = '/x'\n",
        "src/components/Button.tsx": "import { cn } from '@/lib/utils'\nimport logo from '../assets/logo.png'\n"
                                     "export const Button = () => <b className={cn()} />\nexport default Button\n",
        "src/pages/Home.tsx": "import Button from '../components/Button'\n/* import x from './gone' */\n"
                              "export default function Home() { return <Button/> }\n",
    }
    data = {"full_name": "o/site", "branch": "main", "head": "abc", "truncated": False, "files": files,
            "code": [p for p in files if p.startswith("src/")],
            "commits": [{"sha": "f" * 40, "author": "dev", "date": "2026-11-01T00:00:00Z", "subject": "Button",
                         "body": "", "refs": "", "files": ["src/components/Button.tsx"]}]}
    s = Store(tmp_path / "g.db")
    r = remote.load(s, data, "site", set())
    assert r["files"] == 3 and r["import_links"] == 2 and r["aliases"] == ["@/* -> src/*"]
    imp = {(e["src"], e["dst"]) for e in s.edges(rel="imports_from")}
    assert ("code:site:src/components/Button.tsx", "code:site:src/lib/utils.ts") in imp
    assert ("code:site:src/pages/Home.tsx", "code:site:src/components/Button.tsx") in imp
    uses = {e["dst"] for e in s.edges(rel="uses")}
    assert uses == {"code:site:src/lib/utils.ts::cn", "code:site:src/components/Button.tsx::Button"}
    assert s.node("code:site:src/lib/utils.ts::cn")["kind"] == "function"
    assert s.node("code:site:src/lib/utils.ts::API")["kind"] == "symbol"
    assert s.node("repo:site")["attrs"]["remote"] == "o/site" and "path" not in s.node("repo:site")["attrs"]
    assert s.edges(src="git:site:" + "f" * 12, rel="touches")
    assert s.node("file:site:src/components/Button.tsx")["attrs"]["contributors"] == [["dev", 1]]


def test_full_chain_ticket_page_code_deployment_with_authors(tmp_path):
    """Jira epic -> story -> commit -> Python function (remote repo) <- Confluence page, and the
    Databricks job and serving endpoint that run that repo; every object carries who made it."""
    from intelgraph import confluence, databricks, jira, link, query, remote
    from intelgraph.api import App
    s = Store(tmp_path / "g.db")
    jira.load(s, [{"key": "AG-1", "fields": {"summary": "Scoring", "issuetype": {"name": "Epic"},
                                             "reporter": {"displayName": "Priya"}, "created": "2026-10-01T00:00:00Z"}},
                  {"key": "AG-2", "fields": {"summary": "Add score()", "issuetype": {"name": "Story"},
                                             "parent": {"key": "AG-1"}, "assignee": {"displayName": "Ravi"},
                                             "reporter": {"displayName": "Priya"}}}])
    files = {"agent/__init__.py": "", "agent/score.py": "from .util import clamp\n\ndef score(x):\n    return clamp(x)\n",
             "agent/util.py": "import numpy\n\ndef clamp(x):\n    return max(0, x)\n\nclass Box:\n    def open(self):\n        return clamp(1)\n"}
    data = {"full_name": "o/agent", "branch": "main", "head": "abc", "truncated": False, "files": files, "code": list(files),
            "commits": [{"sha": "a" * 40, "author": "ravi", "date": "2026-11-01T00:00:00Z", "subject": "AG-2 add score",
                         "body": "", "refs": "", "files": ["agent/score.py"]}]}
    r = remote.load(s, data, "agent", {"AG"})
    assert r["import_links"] == 1 and r["call_links"] == 2 and r["external_imports"] == 1
    assert s.edges(src="code:agent:agent/score.py::score", dst="code:agent:agent/util.py::clamp", rel="calls")
    assert s.node("code:agent:agent/util.py::Box.open")["attrs"]["end_line"] == 8
    assert s.edges(src="module:agent_score", rel="defined_in")  # other repos' `import agent.score` land here
    owners.assign_authors(s, "agent", "agent/score.py", [("ravi", "2026-11-01T00:00:00Z")] * 4)
    confluence.load(s, [{"id": "9", "title": "Scoring spec", "spaceKey": "ENG", "authorName": "Priya",
                         "createdAt": "2026-10-02T00:00:00Z", "version": {"authorName": "Ravi", "createdAt": "2026-11-02T00:00:00Z"},
                         "body": {"storage": {"value": "<p>AG-2: <code>score()</code> in agent/score.py</p>"}}}], "", {"AG"})
    cfg = {"repos": [{"name": "agent", "github": "o/agent", "url": "https://github.com/o/agent.git"}],
           "databricks": {"endpoints": {"agent-prod": "agent"}}}
    db = databricks.load(s, {
        "repos": [{"path": "/Repos/ravi@x.com/agent", "url": "https://github.com/o/agent.git", "branch": "main",
                   "head_commit_id": "a" * 40}],
        "jobs": [{"job_id": 7, "creator_user_name": "ravi@x.com", "created_time": 1730000000000,
                  "settings": {"name": "nightly score", "git_source": {"git_url": "https://github.com/o/agent", "git_branch": "main"},
                               "tasks": [{"task_key": "t", "spark_python_task": {"python_file": "agent/score.py"}}]}}],
        "endpoints": [{"name": "agent-prod", "creator": "priya@x.com", "last_updated_timestamp": 1731000000000,
                       "config": {"served_entities": [{"entity_name": "main.ml.agent", "entity_version": "3"}]}},
                      {"name": "agent-staging-v2", "creator": "ravi@x.com"}],
        "apps": [{"name": "agent-ui", "creator": "ravi@x.com", "active_deployment": {"source_code_path": "/Repos/ravi@x.com/agent/app"}}],
    }, cfg)
    assert db == {"git_folders": 1, "jobs": 1, "endpoints": 2, "apps": 1, "linked_to_repos": 4}
    assert s.edges(src="dbx:gitfolder:/Repos/ravi@x.com/agent", dst="git:agent:" + "a" * 12, rel="at_commit")
    assert s.edges(src="dbx:job:7", dst="file:agent:agent/score.py", rel="runs")
    assert not s.edges(src="dbx:endpoint:agent-staging-v2", rel="deploys")  # names under 6 chars are never guessed
    link.run(s, {"AG"})
    # the chain, end to end: epic -> story -> commit -> file -> function, page -> story and code, deployment -> repo
    assert s.edges(src="jira:AG-2", dst="jira:AG-1", rel="child_of")
    assert s.edges(src="git:agent:" + "a" * 12, dst="jira:AG-2", rel="mentions")
    assert s.edges(src="conf:9", dst="jira:AG-2", rel="specifies")
    assert any(e["dst"].startswith(("code:agent:", "file:agent:")) for e in s.edges(src="conf:9"))
    assert query.path(s, "dbx:endpoint:agent-prod", "jira:AG-1")
    app = App(tmp_path / "g.db", store=s)
    who = {i: app.call("GET", "/api/owners", {"id": i}, None) for i in
           ("jira:AG-2", "conf:9", "code:agent:agent/score.py::score", "dbx:job:7", "git:agent:" + "a" * 12, "file:agent:agent/score.py")}
    assert who["jira:AG-2"]["created_by"] == "Priya" and who["jira:AG-2"]["assignee"] == "Ravi"
    assert who["conf:9"]["created_by"] == "Priya" and who["conf:9"]["last_changed_by"] == "Ravi"
    assert who["code:agent:agent/score.py::score"]["last_changed_by"] == "ravi"
    assert who["dbx:job:7"]["created_by"] == "ravi@x.com" and who["git:agent:" + "a" * 12]["author"] == "ravi"
    assert who["file:agent:agent/score.py"]["contributors"] == ["ravi"]
    assert any(f["label"] == "score" and f.get("main_author") == "ravi" for f in who["file:agent:agent/score.py"]["functions"])


def test_databricks_endpoint_name_guess_is_inferred(tmp_path):
    from intelgraph import databricks
    s = Store(tmp_path / "g.db")
    s.add_node("repo:requirement-agent", "repo", "requirement-agent")
    cfg = {"repos": [{"name": "requirement-agent", "path": "/x"}]}
    databricks.load(s, {"endpoints": [{"name": "prod-requirement-agent-v2"}]}, cfg)
    e = s.edges(src="dbx:endpoint:prod-requirement-agent-v2", rel="deploys")[0]
    assert e["prov"] == "INFERRED" and e["conf"] == 0.6
