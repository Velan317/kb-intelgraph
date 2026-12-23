"""/map on a deployed app: closed Confluence/Jira sources leak nothing through any /map/api/ route."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb import web_map
from kb.service import Config, create_app
from kb.settings_store import SettingsStore, clean_source

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
SECRETS = ["Zebra Quartz Migration", "quartzbody", "https://wiki.invalid/closed", "Carol Closed", "Dave Closed",
           "Hidden Ticket Title", "tickettext", "https://jira.invalid/browse/SEC-2", "Eve Reporter", "Quartz Spec Page"]
OPEN = ["Open Overview Page", "openbody", "https://wiki.invalid/open", "Alice Open", "Open Ticket Title", "Frank Open"]


def build_graph(path):
    from intelgraph.store import Store
    s = Store(path, content=True)  # bodies kept (a local opt-in): the map must still hide closed ones
    s.add_node("repo:r1", "repo", "r1", acl="code:r1", path="/x", remote="acme/r1")
    s.add_node("file:r1:a.py", "file", "a.py", text="a.py", acl="code:r1", repo="r1", source_file="a.py")
    s.add_node("code:r1:f", "function", "run", text="run", acl="code:r1", repo="r1", source_file="a.py", line=1)
    s.add_edge("file:r1:a.py", "code:r1:f", "contains")
    s.add_node("conf:1", "page", "Open Overview Page", text="Open Overview Page\nopenbody", acl="confluence:OPEN",
               url=OPEN[2], created_by="Alice Open", last_changed_by="Alice Open")
    s.add_node("conf:2", "page", "Quartz Spec Page", text="Quartz Spec Page\nquartzbody", acl="confluence:SECR",
               url=SECRETS[2], created_by="Carol Closed", last_changed_by="Dave Closed")
    s.add_node("jira:OPN-1", "epic", "Open Ticket Title", text="Open Ticket Title\nopentext", acl="jira:OPN",
               key="OPN-1", url="https://jira.invalid/browse/OPN-1", created_by="Frank Open", status="Done")
    s.add_node("jira:SEC-1", "epic", "Zebra Quartz Migration", text="Zebra Quartz Migration\ntickettext", acl="jira:SEC",
               key="SEC-1", url="https://jira.invalid/browse/SEC-1", created_by="Eve Reporter", status="Done")
    s.add_node("jira:SEC-2", "story", "Hidden Ticket Title", text="Hidden Ticket Title\ntickettext", acl="jira:SEC",
               key="SEC-2", url=SECRETS[7], created_by="Eve Reporter", status="Done")
    s.add_node("jira:SECX-1", "story", "Prefix Sibling Title", text="Prefix Sibling Title", acl="jira:SECX", key="SECX-1")
    s.add_node("feature:SEC-1", "feature", "Zebra Quartz Migration", text="Zebra Quartz Migration", acl="jira:SEC",
               anchor="jira:SEC-1", draft=False)
    s.add_node("feature:OPN-1", "feature", "Open Ticket Title", text="Open Ticket Title", acl="jira:OPN",
               anchor="jira:OPN-1", draft=False)
    s.add_edge("feature:SEC-1", "jira:SEC-1", "anchored_to")
    s.add_edge("feature:SEC-1", "file:r1:a.py", "implemented_by", evidence="spec page conf:2 Quartz Spec Page names a.py")
    s.add_edge("feature:OPN-1", "file:r1:a.py", "implemented_by", evidence="spec page conf:1 Open Overview Page")
    s.add_edge("feature:OPN-1", "conf:2", "specified_by", evidence="Quartz Spec Page")
    s.add_edge("feature:OPN-1", "conf:1", "specified_by")
    s.add_edge("conf:2", "jira:SEC-2", "specifies", evidence="Quartz Spec Page")
    s.add_edge("jira:SEC-2", "jira:SEC-1", "child_of")
    s.add_edge("jira:SEC-2", "file:r1:a.py", "implemented_in", evidence="Hidden Ticket Title")
    s.commit()
    s.close()


async def no_fetch(question, max_pages, token_file):
    return {"pages": []}


@pytest.fixture
def client(tmp_path, monkeypatch):
    build_graph(tmp_path / "graph.db")
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)

    async def sees_all(atlassian_file, code_file, site):  # this person's own tokens see everything: only the admin switch limits
        return frozenset({"OPEN", "SECR"}), frozenset({"OPN", "SEC", "SECX"}), frozenset({"acme/r1"})
    monkeypatch.setattr(web_map, "lookup", sees_all)

    async def opens_all(atlassian_file, site, ids):  # ... and can open every page and issue in them
        return set(ids)
    monkeypatch.setattr(web_map, "confirm", opens_all)
    cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "intake-agent"})})
    with TestClient(create_app(cfg, fetch=no_fetch)) as c:
        c.store = SettingsStore(tmp_path / "settings")
        yield c


def open_sources(c, **flags):
    c.store.save("confluence", clean_source("confluence", {"spaces": ["OPEN", "SECR"], **flags.get("confluence", {})}))
    c.store.save("jira", clean_source("jira", {"jql": "project = X", **flags.get("jira", {})}))


def everything(c) -> str:
    """The JSON of every /map/api/ route, for every node id and several searches, as one string."""
    ids = [n["id"] for n in c.get("/map/api/graph", headers=ME).json()["nodes"]]
    ids += ["conf:2", "jira:SEC-1", "jira:SEC-2", "feature:SEC-1", "jira:SECX-1", "file:r1:a.py", "code:r1:f"]
    out = [c.get("/map/api/graph", headers=ME).text, c.get("/map/api/repos", headers=ME).text,
           c.get("/map/api/graph", params={"repo": "r1"}, headers=ME).text]
    for q in ("Zebra", "quartzbody", "Quartz", "tickettext", "Hidden", "Carol", "Prefix", "Open", "openbody", "run"):
        out.append(c.get("/map/api/search", params={"q": q}, headers=ME).text)
    for i in ids:
        for name in ("node", "expand", "impact"):
            out.append(c.get(f"/map/api/{name}", params={"id": i}, headers=ME).text)
        for j in ids:
            out.append(c.get("/map/api/path", params={"a": i, "b": j}, headers=ME).text)
    return "\n".join(out)


def test_deployed_default_hides_closed_sources_everywhere(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client)  # both sources saved, neither opened
    text = everything(client)
    for s in SECRETS + OPEN + ["Prefix Sibling Title", "conf:2", "SEC-1"]:
        assert s not in text, s
    assert "r1" in text and "a.py" in text  # code stays
    assert client.get("/map/api/node", params={"id": "conf:2"}, headers=ME).status_code == 404
    assert client.get("/map/api/impact", params={"id": "feature:SEC-1"}, headers=ME).status_code == 404
    assert client.get("/map/api/search", params={"q": "Zebra"}, headers=ME).json() == []


def test_opening_a_source_shows_it_and_only_it(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client, confluence={"titles_open": True})
    text = everything(client)
    assert "Open Overview Page" in text and "Alice Open" in text
    assert "Open Ticket Title" not in text  # Jira still closed
    for s in ("Quartz Spec Page", "Carol Closed"):
        assert s in text  # Confluence is one source: its closed space is opened with it
    assert client.get("/map/api/search", params={"q": "quartzbody"}, headers=ME).json()  # body words find the open source
    open_sources(client, jira={"titles_open": True})
    text = everything(client)
    assert "Open Ticket Title" in text and "Zebra Quartz Migration" in text
    assert "Prefix Sibling Title" in text  # same source, so the whole Jira site is open
    assert "Open Overview Page" not in text  # Confluence closed again


def test_unreadable_settings_hide_everything(client, monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "kb")
    open_sources(client, confluence={"titles_open": True}, jira={"titles_open": True})
    assert "Open Ticket Title" in everything(client)

    def boom():
        raise OSError("scope down")
    monkeypatch.setattr(SettingsStore, "config", lambda self: boom())
    text = everything(client)
    for s in SECRETS + OPEN:
        assert s not in text, s


def test_local_mode_shows_everything(client, monkeypatch):
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    text = everything(client)  # no Settings at all
    for s in ("Zebra Quartz Migration", "Quartz Spec Page", "Open Overview Page", "Eve Reporter"):
        assert s in text
    assert client.get("/map/api/search", params={"q": "quartzbody"}, headers=ME).json()


def test_settings_flags_are_validated_and_stored(client):
    assert clean_source("confluence", {"spaces": ["A"], "titles_open": "yes"}) == {"spaces": ["A"], "titles_open": False, "titles_only": False}
    assert clean_source("jira", {"jql": "x", "titles_open": True})["titles_open"] is True
    from kb.settings_store import to_toml
    cfg = {"atlassian": {"url": "https://a.atlassian.net", "email": "a@b.co"},
           "confluence": {"spaces": ["A"], "titles_only": True}}
    assert "index_body = false" in to_toml(cfg, "/d/g.db", "/d/w")
    cfg["confluence"]["titles_only"] = False
    assert "index_body" not in to_toml(cfg, "/d/g.db", "/d/w")


def person_sees_all(monkeypatch, graph):
    """Per-person access (always on a deployed app) for a person whose own tokens see every space, project and repository of
    this graph, so only the admin's switches limit. A repository is shown to a person by its code-host name: one is given."""
    import sqlite3
    db = sqlite3.connect(graph)
    db.execute("UPDATE nodes SET attrs = json_set(attrs, '$.remote', 'acme/' || label) WHERE kind = 'repo' AND json_extract(attrs, '$.remote') IS NULL")
    db.commit()
    acls = {r[0] for r in db.execute("SELECT DISTINCT acl FROM nodes")}
    repos = frozenset(r[0] for r in db.execute("SELECT json_extract(attrs, '$.remote') FROM nodes WHERE kind = 'repo'"))
    db.close()

    async def sees(atlassian_file, code_file, site):
        keys = lambda pre: frozenset(a.split(":", 1)[1] for a in acls if a.startswith(pre))  # noqa: E731
        return keys("confluence:"), keys("jira:"), repos
    monkeypatch.setattr(web_map, "lookup", sees)

    async def opens(atlassian_file, site, ids):  # every page and issue opens for this person
        return set(ids)
    monkeypatch.setattr(web_map, "confirm", opens)
