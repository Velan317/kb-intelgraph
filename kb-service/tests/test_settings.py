"""The Settings page: who may change sources, what is validated, that no secret ever leaves, and that a build is safe."""
import base64
import importlib.util
import json
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph" / "src"))
from intelgraph.config import load as load_toml  # noqa: E402
from intelgraph.store import Store  # noqa: E402

from kb.audit_log import HashChainLogger  # noqa: E402
from kb.settings_store import SettingsStore, clean_source, to_toml  # noqa: E402
from kb.web_settings import register_settings  # noqa: E402

ADMIN = {"X-Forwarded-Email": "Admin@X", "X-KB-Console": "1"}
USER = {"X-Forwarded-Email": "user@x", "X-KB-Console": "1"}
AT = {"url": "https://acme.atlassian.net", "email": "bot@acme.com", "token": "ATOK-secret-1234"}
GH = {"repos": [{"name": "kb", "github": "Velan317/kb-intelgraph", "branch": "main"}], "token": "ghp_SECRET-5678"}
SECRETS = [AT["token"], GH["token"]]


class Env:
    def __init__(self, tmp_path, handler=None, runner=None, workspace=None, store=None):
        self.cfg = SimpleNamespace(data=tmp_path / "data")
        self.cfg.data.mkdir()
        self.audit_path = tmp_path / "audit.jsonl"
        self.calls: list[httpx.Request] = []
        self.handler = handler or (lambda req: httpx.Response(200, json={}))
        app = FastAPI()
        register_settings(app, self.cfg, HashChainLogger(self.audit_path), store=store,
                          client_factory=lambda: httpx.Client(transport=httpx.MockTransport(self._serve), timeout=10),
                          runner=runner or (lambda argv, env: (1, "no runner")), workspace=workspace)
        self.c = TestClient(app)

    def _serve(self, req):
        self.calls.append(req)
        return self.handler(req)

    def put(self, name, body, headers=ADMIN):
        return self.c.put(f"/settings/api/sources/{name}", json=body, headers=headers)

    def connect_all(self):
        assert self.put("atlassian", AT).status_code == 200
        assert self.put("confluence", {"spaces": ["ORBIT"]}).status_code == 200
        assert self.put("jira", {"jql": "project = ORB", "project_keys": ["ORB"]}).status_code == 200
        assert self.put("github", GH).status_code == 200

    def audit(self) -> str:
        return self.audit_path.read_text() if self.audit_path.exists() else ""

    def events(self) -> list[dict]:
        return [json.loads(x)["event"] for x in self.audit().splitlines()]

    def wait_build(self):
        for _ in range(100):
            b = self.c.get("/settings/api/state", headers=ADMIN).json()["build"]
            if b["state"] != "running":
                return b
            time.sleep(0.05)
        raise AssertionError("build did not finish")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("KB_ADMINS", "KB_SOURCE_HOSTS", "KB_SOURCES_SCOPE", "DATABRICKS_APP_NAME", "KB_REFRESH_JOB_ID", "GITHUB_API_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("KB_ADMINS", "admin@x")


# ---- who may do what

def test_non_admin_and_missing_header_are_refused_and_audited(tmp_path):
    e = Env(tmp_path)
    assert e.put("atlassian", AT, USER).status_code == 403
    assert e.put("atlassian", AT, {"X-Forwarded-Email": "admin@x"}).status_code == 403  # admin, but no console header
    assert e.c.post("/settings/api/test/github", headers=USER).status_code == 403
    assert e.c.post("/settings/api/build", headers=USER).status_code == 403
    assert e.c.delete("/settings/api/sources/github", headers=USER).status_code == 403
    assert e.c.put("/settings/api/sources/github", json=GH).status_code == 403  # no identity at all
    lines = e.events()
    assert len(lines) == 6 and all(x["decision"] == "deny" for x in lines)
    assert {x["event"] for x in lines} == {"kb_settings_write", "kb_settings_test", "kb_settings_build", "kb_settings_disconnect"}
    assert {x["source"] for x in lines} >= {"atlassian", "github"}
    assert all(len(x["caller"]) == 16 for x in lines)
    assert e.c.get("/settings/api/state", headers=USER).json()["sources"]["atlassian"]["connected"] is False  # nothing was saved


def test_unset_or_empty_kb_admins_means_nobody_is_admin(tmp_path, monkeypatch):
    e = Env(tmp_path)
    for value in (None, "", " , "):
        monkeypatch.delenv("KB_ADMINS", raising=False)
        if value is not None:
            monkeypatch.setenv("KB_ADMINS", value)
        assert e.put("atlassian", AT).status_code == 403
        assert e.c.get("/settings/api/state", headers=ADMIN).json()["admin"] is False


def test_admin_match_is_case_insensitive_and_state_needs_a_login(tmp_path):
    e = Env(tmp_path)
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["admin"] is True  # header says Admin@X, env says admin@x
    assert e.c.get("/settings/api/state").status_code == 401
    r = e.c.get("/settings")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and "KB settings" in r.text


def test_non_admin_sees_state_without_the_email(tmp_path):
    e = Env(tmp_path)
    e.connect_all()
    a = e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]
    u = e.c.get("/settings/api/state", headers=USER).json()
    assert a["email"] == AT["email"] and "email" not in u["sources"]["atlassian"] and u["admin"] is False
    assert u["sources"]["atlassian"]["token_set"] is True and u["sources"]["github"]["repos"][0]["github"] == "Velan317/kb-intelgraph"


# ---- validation

BAD_URLS = ["https://evil.com/.atlassian.net", "https://x.atlassian.net.evil.com", "http://x.atlassian.net", "https://1.2.3.4",
            "https://x.atlassian.net:8443", "https://user@x.atlassian.net", "https://x.atlassian.net/wiki", "https://x.atlassian.net?a=1",
            "https://[::1]", "https://atlassian.net", "https://.atlassian.net", "https://x.atlassian.net\\@evil.com", "", "ftp://x.atlassian.net",
            "https://x.atlassian.net#frag", 7, None]


@pytest.mark.parametrize("url", BAD_URLS)
def test_bad_atlassian_urls_are_rejected(tmp_path, url):
    e = Env(tmp_path)
    assert e.put("atlassian", {**AT, "url": url}).status_code == 400
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["url"] == ""


def test_url_normalised_and_extra_hosts_come_only_from_the_environment(tmp_path, monkeypatch):
    e = Env(tmp_path)
    assert e.put("atlassian", {**AT, "url": "HTTPS://Acme.Atlassian.NET/"}).status_code == 200
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]["atlassian"]["url"] == "https://acme.atlassian.net"
    assert e.put("atlassian", {**AT, "url": "https://jira.corp.example"}).status_code == 400
    monkeypatch.setenv("KB_SOURCE_HOSTS", "jira.corp.example, other.example")
    assert e.put("atlassian", {**AT, "url": "https://jira.corp.example"}).status_code == 200
    assert e.put("atlassian", {**AT, "url": "https://x.jira.corp.example"}).status_code == 400  # exact hosts only


def test_field_validation(tmp_path):
    e = Env(tmp_path)
    assert e.put("atlassian", AT).status_code == 200
    bad = [("atlassian", {**AT, "email": "nope"}), ("atlassian", {**AT, "email": "a@b.co" + "x" * 260}),
           ("atlassian", {**AT, "token": "has space"}), ("atlassian", {**AT, "token": "x" * 513}), ("atlassian", {**AT, "token": "tab\there"}),
           ("confluence", {"spaces": []}), ("confluence", {"spaces": ["bad key"]}), ("confluence", {"spaces": ["a/b"]}),
           ("confluence", {"spaces": [f"S{i}" for i in range(21)]}), ("confluence", {"spaces": ["x" * 65]}), ("confluence", {"spaces": "ORBIT"}),
           ("jira", {"jql": ""}), ("jira", {"jql": "x" * 1001}), ("jira", {"jql": "a\nb"}), ("jira", {"jql": "ok", "project_keys": ["orb"]}),
           ("jira", {"jql": "ok", "project_keys": ["1AB"]}), ("jira", {"jql": "ok", "project_keys": ["A"]}),
           ("jira", {"jql": "ok", "project_keys": [f"P{i}X" for i in range(21)]}),
           ("github", {"repos": []}), ("github", {"repos": [{"name": "a", "github": "noslash", "branch": "main"}]}),
           ("github", {"repos": [{"name": "a", "github": "a/b/c", "branch": "main"}]}),
           ("github", {"repos": [{"name": "a", "github": "../x", "branch": "main"}]}),
           ("github", {"repos": [{"name": "a", "github": "a/b", "branch": "x..y"}]}),
           ("github", {"repos": [{"name": "a", "github": "a/b", "branch": "bad branch"}]}),
           ("github", {"repos": [{"name": "a", "github": "a/b", "branch": "x" * 101}]}),
           ("github", {"repos": [{"name": "a b", "github": "a/b", "branch": "main"}]}),
           ("github", {"repos": [{"name": "..", "github": "a/b", "branch": "main"}]}),
           ("github", {"repos": [{"name": "a", "github": "a/b", "branch": "m"}, {"name": "a", "github": "c/d", "branch": "m"}]}),
           ("github", {"repos": [{"name": f"n{i}", "github": f"o/r{i}", "branch": "m"} for i in range(21)]}),
           ("github", {"repos": [{"name": "a", "github": "a/b"}]}), ("github", {"repos": "x"}), ("github", {**GH, "token": "bad token"})]
    for name, body in bad:
        r = e.put(name, body)
        assert r.status_code == 400, (name, str(body)[:80], r.text)
    assert e.put("atlassian", {**AT, "token": ""}).status_code == 200  # blank = keep
    assert e.c.put("/settings/api/sources/atlassian", content=b"not json", headers=ADMIN).status_code == 400
    assert e.put("slack", {}).status_code == 404 and e.put("atlassian", ["x"]).status_code == 400
    assert e.put("confluence", {"spaces": ["~personal", "ORBIT_2"]}).status_code == 200


def test_confluence_and_jira_need_the_atlassian_account_first(tmp_path):
    e = Env(tmp_path)
    assert e.put("confluence", {"spaces": ["ORBIT"]}).status_code == 400
    assert e.put("jira", {"jql": "project = ORB"}).status_code == 400


# ---- secrets, storage, delete

def test_no_secret_in_any_response_or_the_audit_log(tmp_path):
    seen: list[str] = []

    def handler(req):
        return httpx.Response(401) if "github" in req.url.host else httpx.Response(200, json={"results": [{"key": "ORBIT"}], "issues": []})

    def runner(argv, env):
        return 1, f"fatal: auth failed with {env['GITHUB_TOKEN']} and {env['ATLASSIAN_API_TOKEN']}\nBasic " + \
            base64.b64encode(f"{env['ATLASSIAN_EMAIL']}:{env['ATLASSIAN_API_TOKEN']}".encode()).decode()
    e = Env(tmp_path, handler, runner)
    for name, body in (("atlassian", AT), ("confluence", {"spaces": ["ORBIT"]}), ("github", GH)):
        seen.append(e.put(name, body).text)
    for name in ("confluence", "jira", "github"):
        seen.append(e.c.post(f"/settings/api/test/{name}", headers=ADMIN).text)
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 200
    e.wait_build()
    seen += [e.c.get("/settings/api/state", headers=h).text for h in (ADMIN, USER)] + [e.audit()]
    basic = base64.b64encode(f"{AT['email']}:{AT['token']}".encode()).decode()
    for text in seen:
        for secret in SECRETS + [basic]:
            assert secret not in text and secret[:6] not in text
    state = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert state["build"]["state"] == "failed" and "[redacted]" in state["build"]["message"]


def test_blank_token_keeps_the_stored_one_and_a_new_one_replaces_it(tmp_path):
    e = Env(tmp_path)
    e.put("atlassian", AT)
    e.put("atlassian", {**AT, "token": ""})
    e.put("atlassian", {k: v for k, v in AT.items() if k != "token"})
    store = SettingsStore(e.cfg.data / "settings")
    assert store.token("atlassian") == AT["token"]
    e.put("atlassian", {**AT, "token": "NEW-token-9"})
    assert store.token("atlassian") == "NEW-token-9"


def test_local_files_are_private_and_written_atomically(tmp_path):
    e = Env(tmp_path)
    e.connect_all()
    d = e.cfg.data / "settings"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    for f in ("sources.json", "secrets.json"):
        assert stat.S_IMODE((d / f).stat().st_mode) == 0o600
    assert not list(d.glob("*.tmp"))
    assert "ATOK" not in (d / "sources.json").read_text() and "ATOK" in (d / "secrets.json").read_text()


def test_delete_semantics(tmp_path):
    e = Env(tmp_path)
    e.connect_all()
    store = SettingsStore(e.cfg.data / "settings")
    assert e.c.delete("/settings/api/sources/confluence", headers=ADMIN).status_code == 200
    assert set(store.config()) == {"atlassian", "jira", "github"} and store.token("atlassian")
    assert e.c.delete("/settings/api/sources/github", headers=ADMIN).status_code == 200
    assert "github" not in store.config() and store.token("github") is None and store.token("atlassian")
    assert e.c.delete("/settings/api/sources/atlassian", headers=ADMIN).status_code == 200
    assert store.config() == {} and store.token("atlassian") is None
    assert e.c.delete("/settings/api/sources/nope", headers=ADMIN).status_code == 404
    assert e.c.delete("/settings/api/sources/atlassian", headers=ADMIN).status_code == 200  # already gone: fine


def test_a_damaged_stored_document_reads_as_nothing_connected(tmp_path):
    e = Env(tmp_path)
    e.connect_all()
    (e.cfg.data / "settings" / "sources.json").write_text('{"atlassian": {"url": "https://evil.com", "email": "a@b.co"}}')
    assert SettingsStore(e.cfg.data / "settings").config() == {}


# ---- test connection

def test_confluence_success_sends_the_same_request_the_build_does(tmp_path):
    def handler(req):
        return httpx.Response(200, json={"results": [{"key": "ORBIT"}, {"key": "ENG"}]})
    e = Env(tmp_path, handler)
    e.put("atlassian", AT)
    e.put("confluence", {"spaces": ["ORBIT", "ENG"]})
    r = e.c.post("/settings/api/test/confluence", headers=ADMIN).json()
    assert r["ok"] is True and "ORBIT, ENG" in r["detail"]
    req = e.calls[0]
    assert str(req.url).startswith("https://acme.atlassian.net/wiki/api/v2/spaces") and req.url.params["keys"] == "ORBIT,ENG"
    assert req.headers["authorization"] == "Basic " + base64.b64encode(f"{AT['email']}:{AT['token']}".encode()).decode()
    state = e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]
    assert state["confluence"]["test"]["ok"] is True and state["confluence"]["test"]["at"]


def test_confluence_reports_missing_spaces(tmp_path):
    e = Env(tmp_path, lambda req: httpx.Response(200, json={"results": [{"key": "ORBIT"}]}))
    e.put("atlassian", AT)
    e.put("confluence", {"spaces": ["ORBIT", "GONE"]})
    r = e.c.post("/settings/api/test/confluence", headers=ADMIN).json()
    assert r["ok"] is False and "GONE" in r["detail"] and "ORBIT" not in r["detail"]


def test_jira_runs_the_query_and_reports_total_when_given(tmp_path):
    e = Env(tmp_path, lambda req: httpx.Response(200, json={"issues": [{"key": "ORB-1"}], "total": 42}))
    e.put("atlassian", AT)
    e.put("jira", {"jql": "project = ORB"})
    r = e.c.post("/settings/api/test/jira", headers=ADMIN).json()
    assert r["ok"] and "42" in r["detail"]
    q = e.calls[0].url
    assert q.path == "/rest/api/3/search/jql" and q.params["jql"] == "project = ORB" and q.params["maxResults"] == "1"
    e.handler = lambda req: httpx.Response(200, json={"issues": [], "isLast": True})
    assert "no matching" in e.c.post("/settings/api/test/jira", headers=ADMIN).json()["detail"]


@pytest.mark.parametrize("response,words", [
    (httpx.Response(401, text="body with ATOK-secret-1234"), "rejected the email or token"),
    (httpx.Response(403), "not allowed"), (httpx.Response(404), "not found at that site"),
    (httpx.Response(429), "rate limiting"), (httpx.Response(503, text="<html>secret</html>"), "error (503)"),
    (httpx.Response(302, headers={"location": "https://evil.com/"}), "redirected"),
    (httpx.Response(200, text="<html>login page</html>"), "not what"),
    (httpx.ConnectTimeout("t https://acme.atlassian.net with ATOK-secret-1234"), "timed out"),
    (httpx.ConnectError("dns ATOK-secret-1234"), "could not connect")])
def test_confluence_failures_are_mapped_to_plain_sentences(tmp_path, response, words):
    def handler(req):
        if isinstance(response, Exception):
            raise response
        return response
    e = Env(tmp_path, handler)
    e.put("atlassian", AT)
    e.put("confluence", {"spaces": ["ORBIT"]})
    r = e.c.post("/settings/api/test/confluence", headers=ADMIN)
    d = r.json()
    assert d["ok"] is False and words in d["detail"].lower()
    assert "ATOK" not in r.text and "evil.com" not in r.text and "secret" not in r.text.replace("ATOK-secret", "")
    assert len(e.calls) == 1  # the redirect was not followed


def test_jira_bad_query_and_unconnected_sources(tmp_path):
    e = Env(tmp_path, lambda req: httpx.Response(400, json={"errorMessages": ["secret details"]}))
    assert "Not connected" in e.c.post("/settings/api/test/confluence", headers=ADMIN).json()["detail"]
    e.put("atlassian", AT)
    e.put("jira", {"jql": "bad ((("})
    r = e.c.post("/settings/api/test/jira", headers=ADMIN)
    assert r.json()["ok"] is False and "did not accept" in r.json()["detail"] and "secret" not in r.text
    assert e.c.post("/settings/api/test/atlassian", headers=ADMIN).status_code == 404


def test_github_checks_each_repo_and_branch_with_the_configured_base(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3/")

    def handler(req):
        assert req.url.host == "ghe.example" and req.headers["authorization"] == "Bearer " + GH["token"]
        return httpx.Response(200 if "good" in req.url.path else 404)
    e = Env(tmp_path, handler)
    e.put("github", {"repos": [{"name": "a", "github": "o/good", "branch": "feature/x"}, {"name": "b", "github": "o/bad", "branch": "main"}],
                     "token": GH["token"]})
    r = e.c.post("/settings/api/test/github", headers=ADMIN).json()
    assert r["ok"] is False and [x["ok"] for x in r["repos"]] == [True, False] and "b" in r["detail"]
    assert "private" in r["repos"][1]["detail"]
    assert e.calls[0].url.path == "/api/v3/repos/o/good/branches/feature/x"


def test_github_without_a_token_sends_no_authorization(tmp_path):
    def handler(req):
        assert "authorization" not in req.headers
        return httpx.Response(200)
    e = Env(tmp_path, handler)
    e.put("github", {"repos": GH["repos"]})
    assert e.c.post("/settings/api/test/github", headers=ADMIN).json()["ok"] is True


def test_changing_a_source_clears_its_last_test_result(tmp_path):
    e = Env(tmp_path, lambda req: httpx.Response(200))
    e.put("github", {"repos": GH["repos"]})
    e.c.post("/settings/api/test/github", headers=ADMIN)
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]["github"]["test"]
    e.put("github", {"repos": GH["repos"]})
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["sources"]["github"]["test"] is None


# ---- build

def make_graph(path: Path, marker: str):
    s = Store(path)
    s.add_node(marker, "page", marker)
    s.close()


def good_runner(argv, env):
    assert argv[argv.index("--db") - 1] == "intelgraph.cli" and argv[-1] == "build"
    assert env["GITHUB_TOKEN"] == GH["token"] and env["ATLASSIAN_EMAIL"] == AT["email"]
    assert "KB_SIGNING_KEY" not in env and not any(GH["token"] in a for a in argv)  # secrets only in the child's environment
    cfg = load_toml(argv[argv.index("--config") + 1])
    assert cfg["repos"][0]["remote"] and cfg["jira"]["jql"] == "project = ORB"
    db = Path(argv[argv.index("--db") + 1])
    s = Store(db)
    s.add_node("new:1", "page", "New one")
    s.add_node("new:2", "page", "New two")
    s.add_edge("new:1", "new:2", "links", "EXTRACTED")
    s.close()
    return 0, "done"


def test_build_success_swaps_the_graph_in(tmp_path):
    e = Env(tmp_path, runner=good_runner)
    e.connect_all()
    live = e.cfg.data / "graph.db"
    make_graph(live, "old:1")
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 200
    b = e.wait_build()
    assert b["state"] == "ok" and "2 nodes and 1 edges" in b["message"]
    ids = {r[0] for r in __import__("sqlite3").connect(live).execute("SELECT id FROM nodes")}
    assert "new:1" in ids and "old:1" not in ids
    g = e.c.get("/settings/api/state", headers=ADMIN).json()["graph"]
    assert g["exists"] and g["nodes"] == 2 and g["edges"] == 1 and g["modified"]
    assert not list((e.cfg.data / "settings").glob("build-*"))  # temp build dir removed
    assert '"kb_settings_build_finished"' in e.audit()


def test_build_failure_keeps_the_old_graph_and_redacts(tmp_path):
    def runner(argv, env):
        Path(argv[argv.index("--db") + 1]).write_bytes(b"half written")  # a partial file must never be published
        return 1, "line\n" * 20 + f"error using {env['GITHUB_TOKEN']} / {env['ATLASSIAN_API_TOKEN']}"
    e = Env(tmp_path, runner=runner)
    e.connect_all()
    live = e.cfg.data / "graph.db"
    make_graph(live, "old:1")
    before = live.read_bytes()
    e.c.post("/settings/api/build", headers=ADMIN)
    b = e.wait_build()
    assert b["state"] == "failed" and "[redacted]" in b["message"] and not any(s in b["message"] for s in SECRETS)
    assert live.read_bytes() == before


def test_a_crashing_runner_is_recorded_not_stuck_on_running(tmp_path):
    def runner(argv, env):
        raise ValueError(f"crash with {env['GITHUB_TOKEN']}")
    e = Env(tmp_path, runner=runner)
    e.connect_all()
    e.c.post("/settings/api/build", headers=ADMIN)
    b = e.wait_build()
    assert b["state"] == "failed" and not any(s in json.dumps(b) for s in SECRETS)


def test_second_start_while_running_is_409(tmp_path):
    gate, started = threading.Event(), threading.Event()

    def runner(argv, env):
        started.set()
        gate.wait(5)
        return good_runner(argv, env)
    e = Env(tmp_path, runner=runner)
    e.connect_all()
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 200
    assert started.wait(5)
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["build"]["state"] == "running"
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 409
    gate.set()
    assert e.wait_build()["state"] == "ok"


def test_build_needs_a_source_and_an_installed_cli(tmp_path, monkeypatch):
    e = Env(tmp_path, runner=good_runner)
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 400
    e.connect_all()
    monkeypatch.setattr("kb.settings_build.cli_available", lambda: False)
    r = e.c.post("/settings/api/build", headers=ADMIN)
    assert r.status_code == 503 and "not installed" in r.json()["detail"]
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["build_available"] is False and "not installed" in s["build_unavailable_reason"]


# ---- to_toml

def test_to_toml_loads_with_intelgraph(tmp_path):
    doc = {"atlassian": {"url": "https://acme.atlassian.net", "email": "a@b.co"},
           "confluence": {"spaces": ["ORBIT", "~me"]}, "jira": {"jql": 'project = "ORB" AND text ~ "a\\b"', "project_keys": ["ORB"]},
           "github": {"repos": [{"name": "kb", "github": "Velan317/kb-intelgraph", "branch": "feat/x"}]}}
    p = tmp_path / "c.toml"
    p.write_text(to_toml(doc, tmp_path / "g.db", tmp_path / "w"))
    c = load_toml(p)
    assert c["repos"] == [{"name": "kb", "remote": True, "github": "Velan317/kb-intelgraph", "branch": "feat/x"}]
    assert c["jira"] == {"url": "https://acme.atlassian.net", "jql": 'project = "ORB" AND text ~ "a\\b"'}
    assert c["confluence"] == {"url": "https://acme.atlassian.net", "spaces": ["ORBIT", "~me"]} and c["project_keys"] == ["ORB"]
    assert c["db"] == str(tmp_path / "g.db") and c["workdir"] == str(tmp_path / "w")
    p.write_text(to_toml({"github": doc["github"]}, tmp_path / "g.db", tmp_path / "w"))  # GitHub only
    assert "jira" not in load_toml(p) and "confluence" not in load_toml(p)


def test_to_toml_revalidates_what_it_renders(tmp_path):
    with pytest.raises(ValueError):
        to_toml({"atlassian": {"url": "https://evil.com", "email": "a@b.co"}}, "g.db", "w")
    with pytest.raises(ValueError):
        clean_source("jira", {"jql": 'x"\ninjected = 1'})


# ---- Databricks paths: fake clients only, never run against a real workspace

class NotFound(Exception):
    pass


class FakeSecrets:
    def __init__(self):
        self.data: dict = {}
        self.calls: list = []

    def put_secret(self, scope, key, *, bytes_value=None, string_value=None):
        self.calls.append(("put", scope, key))
        self.data[(scope, key)] = string_value

    def get_secret(self, scope, key):
        from databricks.sdk.errors import NotFound as RealNotFound
        if (scope, key) not in self.data:
            raise RealNotFound("missing")
        return SimpleNamespace(key=key, value=base64.b64encode(self.data[(scope, key)].encode()).decode())

    def delete_secret(self, scope, key):
        from databricks.sdk.errors import NotFound as RealNotFound
        if self.data.pop((scope, key), None) is None:
            raise RealNotFound("missing")


def test_databricks_store_uses_secret_keys_and_decodes_base64(tmp_path):
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    store = SettingsStore(tmp_path, "scope1", ws)
    store.save("atlassian", clean_source("atlassian", AT), AT["token"])
    store.save("github", clean_source("github", GH), GH["token"])
    assert set(k for _, k in secrets.data) == {"sources-config", "atlassian-api-token", "github-token"}
    assert AT["token"] not in secrets.data[("scope1", "sources-config")]
    assert store.token("atlassian") == AT["token"] and store.config()["github"]["repos"][0]["name"] == "kb"
    store.save("atlassian", clean_source("atlassian", AT))  # no token: the stored one stays
    assert store.token("atlassian") == AT["token"]
    store.disconnect("atlassian")
    assert store.token("atlassian") is None and "atlassian" not in store.config() and store.token("github")
    store.disconnect("atlassian")  # deleting what is gone is fine
    assert not list(tmp_path.iterdir())  # nothing written locally in this mode


def test_databricks_mode_through_the_routes(tmp_path):
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    e = Env(tmp_path, store=SettingsStore(tmp_path / "unused", "scope1", ws))
    e.connect_all()
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["sources"]["atlassian"]["token_set"] and s["sources"]["github"]["connected"]
    assert all(AT["token"] not in v for v in secrets.data.values() if v != AT["token"])


class FakeJobs:
    def __init__(self, life="RUNNING", result=None):
        self.life, self.result, self.triggered = life, result, []

    def run_now(self, job_id):
        self.triggered.append(job_id)
        return SimpleNamespace(run_id=77)

    def get_run(self, run_id):
        assert run_id == 77
        return SimpleNamespace(state=SimpleNamespace(life_cycle_state=SimpleNamespace(value=self.life),
                                                     result_state=SimpleNamespace(value=self.result) if self.result else None))


def test_databricks_build_triggers_the_refresh_job(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb-service")
    jobs, secrets = FakeJobs(), FakeSecrets()
    ws = lambda: SimpleNamespace(jobs=jobs, secrets=secrets)  # noqa: E731
    e = Env(tmp_path, workspace=ws, store=SettingsStore(tmp_path / "x", "s", ws))
    e.connect_all()
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["build_available"] is False and s["build_unavailable_reason"] == "the refresh job is not deployed"
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 503
    monkeypatch.setenv("KB_REFRESH_JOB_ID", "123")
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 200
    assert jobs.triggered == [123]
    s = e.c.get("/settings/api/state", headers=ADMIN).json()
    assert s["build"]["state"] == "running" and "77" in s["build"]["message"]
    assert e.c.post("/settings/api/build", headers=ADMIN).status_code == 409
    jobs.life, jobs.result = "TERMINATED", "SUCCESS"
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["build"]["state"] == "ok"
    jobs.life = "RUNNING"
    e.c.post("/settings/api/build", headers=ADMIN)
    jobs.life, jobs.result = "TERMINATED", "FAILED"
    assert e.c.get("/settings/api/state", headers=ADMIN).json()["build"]["state"] == "failed"


def test_build_job_writes_toml_from_the_sources_scope(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("build_graph", Path(__file__).resolve().parents[1] / "deploy/databricks/jobs/build_graph.py")
    job = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    spec.loader.exec_module(job)
    secrets = FakeSecrets()
    ws = lambda: SimpleNamespace(secrets=secrets)  # noqa: E731
    seed = SettingsStore(tmp_path / "seed", "sc", ws)
    seed.save("atlassian", clean_source("atlassian", AT), AT["token"])
    seed.save("github", clean_source("github", GH), GH["token"])
    seed.save("jira", clean_source("jira", {"jql": "project = ORB"}))
    for k in ("ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    path = job.config_from_scope("sc", work, ws)
    cfg = load_toml(path)
    assert cfg["repos"][0]["github"] == "Velan317/kb-intelgraph" and cfg["jira"]["url"] == AT["url"]
    import os
    assert os.environ["ATLASSIAN_API_TOKEN"] == AT["token"] and os.environ["GITHUB_TOKEN"] == GH["token"]
    assert AT["token"] not in path.read_text() and stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.delenv("ATLASSIAN_EMAIL"), monkeypatch.delenv("ATLASSIAN_API_TOKEN"), monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit):
        job.config_from_scope("empty", work, ws)


def test_create_app_serves_the_settings_routes(tmp_path):
    from kb.service import Config, create_app
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@x": "requirement-agent"})})
    with TestClient(create_app(cfg, fetch=lambda *a: None)) as c:
        assert c.get("/settings").status_code == 200
        assert c.get("/settings/api/state", headers=USER).json()["admin"] is False
        assert "/settings" in c.get("/").text


def test_build_with_github_needs_a_saved_token(tmp_path):
    e = Env(tmp_path, runner=good_runner)
    assert e.put("github", {"repos": GH["repos"]}).status_code == 200
    r = e.c.post("/settings/api/build", headers=ADMIN)
    assert r.status_code == 400 and "GitHub token" in r.json()["detail"]
