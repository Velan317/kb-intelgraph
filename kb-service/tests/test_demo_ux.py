"""Demo/usability behaviour: offline sample pages, the console state, map links, loopback sign-in redirect."""
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from kb.confluence_connector import SIGN_IN
from kb.service import Config, create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ORBIT = Path(__file__).resolve().parents[2] / "eval/orbit/pages.json"
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}


def client(tmp_path, fetch=None):
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@x": "intake-agent"})})
    return TestClient(create_app(cfg, fetch=fetch))


def test_state_is_quiet_without_demo(tmp_path, monkeypatch):
    monkeypatch.delenv("KB_DEMO_PAGES", raising=False)
    with client(tmp_path) as c:
        assert c.get("/console/api/state").status_code == 401
        d = c.get("/console/api/state", headers=ME).json()
    assert d == {"graph": False, "model": None, "demo": False, "shared_read": False, "signed_in": False, "code_token": False, "code_login": None, "examples": []}


def test_demo_pages_answer_without_sign_in(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_DEMO_PAGES", str(ORBIT))
    monkeypatch.setenv("KB_EMBEDDING_BACKEND", "hash")
    with client(tmp_path) as c:
        st = c.get("/console/api/state", headers=ME).json()
        assert st["demo"] and 0 < len(st["examples"]) <= 4
        d = c.post("/console/api/ask", json={"question": st["examples"][0]}, headers=ME).json()
    assert "sign_in" not in d and d["retrieval"]["sources"]


def test_sign_in_redirect_is_http_only_on_loopback(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_URL", raising=False)
    seen = {}
    for host in ("127.0.0.1:8780", "example.com"):
        async def f(q, n, t, host=host):
            seen[host] = SIGN_IN.get()["redirect_uri"]
            return {"pages": []}
        with client(tmp_path / host.split(":")[0], f) as c:
            c.post("/console/api/ask", json={"question": "x"}, headers=ME | {"Host": host})
    assert seen == {"127.0.0.1:8780": "http://127.0.0.1:8780/console/callback", "example.com": "https://example.com/console/callback"}


def test_map_has_links_back(tmp_path):
    with client(tmp_path) as c:
        page = c.get("/map", headers=ME).text
        assert 'href="/">Console</a>' in page and 'href="/settings">Settings</a>' in page
        assert ".top-actions a" in c.get("/map/static/override.css").text
