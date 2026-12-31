"""Live builds drop pages and issues deleted at the source; they never delete on doubt."""
import json

import pytest

from intelgraph import build, confluence, jira
from intelgraph.store import Store

URL = "https://x.atlassian.net"


def seeded(tmp_path):
    s = Store(tmp_path / "g.db")
    for pid, space in (("1", "ENG"), ("2", "ENG"), ("3", "OPS")):
        s.add_node(f"conf:{pid}", "page", pid, space=space, page_id=pid)
    s.add_node("conf:9", "page", "9", stub=True, space="ENG")
    for key in ("PAY-1", "PAY-2", "ZZ-1"):
        s.add_node(f"jira:{key}", "story", key, key=key)
    s.add_node("jira:PAY-9", "issue", "PAY-9", stub=True)
    return s


def args(**kw):
    return build.Args(**{**dict(jira_url=URL, jql="project = PAY", space="ENG", project_keys="PAY", incremental=True), **kw})


def fake(monkeypatch, pages=("1",), keys=("PAY-1",), boom=False):
    def live(url, space):
        if boom:
            raise RuntimeError("HTTP 500")
        return set(pages)
    monkeypatch.setattr(confluence, "fetch", lambda *a, **k: [])
    monkeypatch.setattr(jira, "fetch", lambda *a, **k: [])
    monkeypatch.setattr(confluence, "live_ids", live)
    monkeypatch.setattr(jira, "live_keys", lambda url, jql: live(url, jql) and set(keys))


def ids(s, prefix):
    return {n["id"] for n in s.nodes(prefix=prefix)}


def test_deleted_page_and_issue_are_removed(tmp_path, monkeypatch):
    s = seeded(tmp_path)
    fake(monkeypatch)
    r = build.run(s, args(), record=False)
    assert r["confluence_removed"] == 1 and r["jira_removed"] == 1
    assert ids(s, "conf:") == {"conf:1", "conf:3", "conf:9"}  # 2 gone; other space and stub stay
    assert ids(s, "jira:") == {"jira:PAY-1", "jira:ZZ-1", "jira:PAY-9"}  # other project and stub stay


@pytest.mark.parametrize("pages,keys,boom", [((), (), False), (("1",), ("PAY-1",), True)])
def test_empty_or_failed_listing_deletes_nothing(tmp_path, monkeypatch, pages, keys, boom):
    s = seeded(tmp_path)
    before = (ids(s, "conf:"), ids(s, "jira:"))
    fake(monkeypatch, pages, keys, boom)
    r = build.run(s, args(), record=False)
    assert (ids(s, "conf:"), ids(s, "jira:")) == before
    assert set(r["reconcile_skipped"]) == {"confluence", "jira"} and "confluence_removed" not in r


def test_no_project_keys_means_no_jira_deletion(tmp_path, monkeypatch):
    s = seeded(tmp_path)
    fake(monkeypatch)
    r = build.run(s, args(project_keys=""), record=False)
    assert "jira_removed" not in r and "jira:PAY-2" in ids(s, "jira:") and r["confluence_removed"] == 1


def test_json_builds_never_reconcile(tmp_path, monkeypatch):
    s = seeded(tmp_path)
    fake(monkeypatch)
    (tmp_path / "i.json").write_text("[]")
    (tmp_path / "p.json").write_text("[]")
    r = build.Args(jira_json=str(tmp_path / "i.json"), confluence_json=str(tmp_path / "p.json"), project_keys="PAY")
    r = build.run(s, r, record=False)
    assert not any(k.endswith("_removed") for k in r) and "conf:2" in ids(s, "conf:") and "jira:PAY-2" in ids(s, "jira:")


def test_listing_requests_no_body_and_pages(monkeypatch):
    calls = []

    def get(url, params=None, retries=3):
        calls.append((url, params))
        if url.endswith("/spaces"):
            return {"results": [{"id": "7"}]}
        return {"results": [{"id": 1}], "_links": {"next": "/wiki/n"}} if len(calls) == 2 else {"results": [{"id": 2}]}
    monkeypatch.setattr(confluence, "get_json", get)
    assert confluence.live_ids(URL, "ENG") == {"1", "2"} and "body-format" not in calls[1][1]


def test_truncated_listing_deletes_nothing(tmp_path, monkeypatch):
    s = seeded(tmp_path)
    for i in range(60):
        s.add_node(f"conf:b{i}", "page", str(i), space="ENG", page_id=str(i))
    fake(monkeypatch)  # lists one page of 63: far past max_drop
    r = build.run(s, args(project_keys=""), record=False)
    assert "confluence_removed" not in r and "would remove" in r["reconcile_skipped"]["confluence"] and len(ids(s, "conf:")) == 64


def test_guard_refuses_lost_links(tmp_path, monkeypatch):
    db = tmp_path / "g.db"
    s = Store(db)
    for i in range(4):
        s.add_node(f"code:acme:{i}", "function", str(i))
        s.add_edge(f"code:acme:{i}", f"code:acme:{(i + 1) % 4}", "calls")
    s.commit()
    s.close()
    monkeypatch.setattr(build, "run", lambda store, a, cfg, record: store.db.execute("DELETE FROM edges") and {})
    with pytest.raises(build.GuardError, match="rel:calls 4->0"):
        build.guarded(db, build.Args(), min_nodes=1)


def test_failed_source_marks_build_degraded(tmp_path, monkeypatch):
    from intelgraph import sources
    monkeypatch.setattr(sources, "sync_all", lambda *a, **k: {"jenkins:ci": {"error": "HTTP 500 from https://ci.example.com/job"},
                                                                    "confluence:ORB": {"error": 'GET https://x/wiki -> HTTP 403 {"message": "page body text"}'}})
    s = Store(tmp_path / "g.db")
    r = build.run(s, build.Args(), {"workdir": str(tmp_path), "repos": []}, record=False)
    assert r["degraded"] and json.loads(s.get_meta("source_errors")) == {"jenkins:ci": "HTTP 500", "confluence:ORB": "GET <redacted> -> HTTP 403"}  # never a response body
    assert build.run(s, build.Args(), record=False).get("degraded") is None and s.get_meta("source_errors") == "{}"


def test_empty_extraction_keeps_loaded_repo(tmp_path, monkeypatch):
    from intelgraph import code
    s = Store(tmp_path / "g.db")
    s.add_node("code:acme:f", "function", "f")
    monkeypatch.setattr(code, "extract", lambda *a: {"nodes": [], "links": []})
    r = {}
    build._code(s, r, tmp_path, "acme", None, tmp_path, {})
    assert "acme" in r["code_errors"] and s.node("code:acme:f")
