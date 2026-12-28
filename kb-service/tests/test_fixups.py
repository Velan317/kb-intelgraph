"""Fix-ups from a live run: related lists follow the subject, a vague request with two products is asked back,
a development request wastes no model call, touches follows imports."""
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb import agentic, generation, llm_rerank, local_models, web_map
from kb import request_kinds as rk
from kb.service import Config, create_app, sign
from kb.settings_store import SettingsStore

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
ME = {"X-Forwarded-Email": "me@x", "X-KB-Console": "1"}
DEV = "i want to add an upload feature to my intake agent"
LUMEN = [{"id": "5", "title": "Lumen Scan: Image and File Upload Design", "url": "https://x/wiki/5",
          "body": "Lumen Scan lets users upload images. Upload cuts each file into 2 MB chunks."},
         {"id": "6", "title": "Lumen Scan: Batch Upload Limits", "url": "https://x/wiki/6",
          "body": "Lumen Scan upload accepts 25 MB per file. A batch upload holds 40 files."}]
ORBIT = [{"id": "7", "title": "Delivery Retry Policy", "url": "https://x/wiki/7",
          "body": "Orbit Notify retries a failed message 5 times. Retry waits grow each time."}]


def build(path):
    from intelgraph.store import Store
    s = Store(path, content=True)  # this fixture models a graph that keeps bodies (a local opt-in)
    s.add_node("repo:intake-agent", "repo", "intake-agent", acl="code:ra", path="/x")
    for f, line in (("search.py", 3), ("files.py", 1), ("agent.py", 1)):
        s.add_node(f"file:intake-agent:{f}", "file", f, text=f"{f} uploaded files", acl="code:ra", repo="intake-agent", source_file=f)
        s.add_node(f"code:intake-agent:{f}", "module", f[:-3], text=f"{f[:-3]} upload", acl="code:ra", repo="intake-agent", source_file=f, line=line)
        s.add_edge(f"file:intake-agent:{f}", f"code:intake-agent:{f}", "contains")
    s.add_edge("code:intake-agent:search.py", "code:intake-agent:files.py", "imports_from")  # search imports files
    s.add_edge("code:intake-agent:agent.py", "code:intake-agent:search.py", "imports_from")  # agent imports search
    s.add_node("git:intake-agent:a1", "commit", "Read uploaded files by conversation", text="Read uploaded files by conversation",
               acl="code:ra", repo="intake-agent", author="Dev One", date="2026-11-02")
    s.add_node("git:intake-agent:a2", "commit", "Skeleton and search", text="Skeleton and search", acl="code:ra",
               repo="intake-agent", author="Dev One", date="2026-10-01")
    s.add_node("jira:RA-7", "story", "Uploaded-file knowledge for the intake agent", text="Uploaded-file knowledge for the intake agent",
               acl="jira:RA", key="RA-7", status="Done")
    s.add_node("jira:RA-1", "story", "Intake agent skeleton", text="Intake agent skeleton to send a message to the model", acl="jira:RA",
               key="RA-1", status="Done")
    s.add_node("conf:7", "page", "Delivery Retry Policy", text="Orbit Notify retries a failed message 5 times before giving up",
               acl="confluence:OPEN", page_id="7")
    s.add_edge("git:intake-agent:a1", "file:intake-agent:files.py", "touches")
    s.add_node("file:intake-agent:__init__.py", "file", "__init__.py", text="__init__.py", acl="code:ra", repo="intake-agent", source_file="__init__.py")
    s.add_edge("git:intake-agent:a2", "file:intake-agent:__init__.py", "touches")  # only the skeleton commit leads here
    s.add_edge("git:intake-agent:a1", "jira:RA-7", "mentions")
    s.add_edge("git:intake-agent:a2", "jira:RA-1", "mentions")
    s.commit()
    s.close()


class Count:
    chat = scores = rewrite = 0


@pytest.fixture
def make(tmp_path, monkeypatch):
    pages = {"list": LUMEN}

    async def by_ids(ids, tok):
        return [p for p in pages["list"] if p["id"] in ids]

    async def search(q, n, tok):
        return {"pages": pages["list"]}
    import kb.confluence_connector as cc
    monkeypatch.setattr(cc, "fetch_by_ids", by_ids)
    monkeypatch.setattr(cc, "fetch_pages", lambda q, max_pages, token_file: search(q, max_pages, token_file))
    Count.chat = Count.scores = Count.rewrite = 0

    def chat(system, user, max_tokens=400):
        Count.chat += 1
        return ""  # the analysis falls back to its rules; the answer is empty
    monkeypatch.setattr(generation, "chat", chat)
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0 if "pload" in t else -5.0 for t in texts])
    monkeypatch.setattr(web_map, "SETTINGS_TTL", 0)
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)

    def go(page_list=LUMEN, llm=False, hosted_rerank=False):
        pages["list"] = page_list
        if llm:
            monkeypatch.setenv("KB_LLM", "databricks:stub")
        else:
            monkeypatch.delenv("KB_LLM", raising=False)
        if hosted_rerank:
            monkeypatch.setenv("KB_RERANKER", "llm:stub")

            def scores(endpoint, question, passages, subject=None, topic=""):
                Count.scores += 1
                return [0.9 if "pload" in p else 0.0 for p in passages]
            monkeypatch.setattr(llm_rerank, "scores", scores)
        build(tmp_path / "graph.db")
        cfg = Config({"KB_SIGNING_KEY": "k", "KB_DATA_DIR": str(tmp_path), "KB_AGENT_PRINCIPALS": json.dumps({"sp@example": "intake-agent"})})
        c = TestClient(create_app(cfg))
        c.store, c.graph = SettingsStore(tmp_path / "settings"), tmp_path / "graph.db"
        return c
    return go


def ask(c, q, **extra):
    r = c.post("/console/api/ask", json={"question": q, **extra}, headers=ME)
    assert r.status_code == 200, r.text
    return r.json()


def test_model_calls_of_a_development_request(make):
    with make(llm=True, hosted_rerank=True) as c:
        d = ask(c, DEV, agentic=True)
    print("CALLS", Count.chat, Count.scores, d["retrieval"]["status"])
    assert d["kind"] == "dev_request" and d["outcome"] == "existing_work_found"
    assert (Count.chat, Count.scores) == (0, 0)  # fixed cost: no search or analysis model call by default; graph passages are not worth a hosted re-rank


RETRY = "How many times will Orbit Notify try to send a message before giving up?"


def dump(d):  # everything a person is shown except the evidence panel
    return json.dumps({k: v for k, v in d.items() if k not in ("retrieval", "passes", "draft", "final")})


def test_related_lists_follow_the_subject(make):
    with make() as c:
        other = ask(c, "how does it handle uploads (subject: Lumen Scan)")
        mine = ask(c, "how does it handle uploads (subject: intake agent)")
    assert other["subject"] == "lumen scan" and other["related"] == {"code": [], "changes": [], "issues": []}
    assert "intake-agent" not in dump(other) and "RA-7" not in dump(other)
    assert not other.get("touches") and not other.get("owners")
    assert {i["key"] for i in mine["related"]["issues"]} == {"RA-7"}  # RA-1 is about the subject but not about uploads
    assert all(x["repo"] == "intake-agent" for x in mine["related"]["code"] + mine["related"]["changes"])


def test_without_a_subject_weak_matches_are_dropped(make):
    from intelgraph.locate import locate
    from intelgraph.store import Store
    with make(ORBIT) as c:
        raw = locate(Store(c.graph), RETRY)
        d = ask(c, RETRY)
    assert [i["key"] for i in raw["issues"]] == ["RA-1"] and raw["issues"][0]["score"] < rk.FLOOR  # the graph does match it, weakly
    assert d["subject"] == "" and d["related"] == {"code": [], "changes": [], "issues": []}, d["related"]
    assert "RA-1" not in " ".join(s["title"] for s in d["retrieval"]["sources"])  # nor is it read as evidence


def test_graph_passages_of_another_subject_never_reach_the_sources(make):
    with make() as c:
        d = ask(c, "how does it handle uploads (subject: Lumen Scan)")
        mine = ask(c, "how does it handle uploads (subject: intake agent)")
    assert d["retrieval"]["sources"] and all(s["title"].startswith("Lumen Scan") for s in d["retrieval"]["sources"])
    titles = [s["title"] for s in mine["retrieval"]["sources"]]
    assert titles and not any(t.startswith("Lumen Scan") for t in titles) and any(t.startswith("commit ") or t.startswith("RA-") for t in titles)


def test_a_ticket_named_by_an_on_subject_commit_stays(make):
    from intelgraph.store import Store
    with make() as c:
        s = Store(c.graph)
        s.add_node("jira:RA-9", "story", "Chunked transfer", text="Chunked transfer upload", acl="jira:RA", key="RA-9", status="Open")
        s.add_edge("git:intake-agent:a1", "jira:RA-9", "mentions")
        s.commit()
        s.close()
        d = ask(c, "how does it handle uploads (subject: intake agent)")
    assert "RA-9" in {i["key"] for i in d["related"]["issues"]}  # its title never names the product, the commit's repository does


def test_touches_follows_imports_between_located_files(make):
    with make() as c:
        d = ask(c, DEV)
    # files.py is imported by search.py, which agent.py imports; all three are located, so each is looked up alone
    assert d["touches"]["files"] == ["agent.py", "search.py"] and d["touches"]["dependents"] >= 2  # was 0 and []: each file's importers were hidden by the others


def test_vague_with_two_subjects_is_asked_back_and_one_subject_is_answered(make, monkeypatch):
    with make(llm=True) as c:
        d = ask(c, "tell me about uploads")
        assert d["kind"] == "vague" and d["outcome"] == "needs_clarification" and d["final"] is None
        got = {x["subject"]: x for x in d["clarify"]["choices"]}
        assert set(got) == {"intake-agent", "Lumen Scan"} and got["Lumen Scan"]["detail"] == "documentation, 2 pages"
        again = ask(c, "tell me about uploads (subject: Lumen Scan)")  # what the page sends when the choice is clicked
        assert again["subject"] == "lumen scan" and "clarify" not in again
        assert again["retrieval"]["sources"] and all(s["title"].startswith("Lumen Scan") for s in again["retrieval"]["sources"])
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0 if "etr" in t else -5.0 for t in texts])
    with make(ORBIT, llm=True) as c:
        one = ask(c, "tell me about retries")  # candidates: nothing from the graph, one page that names no product
    assert one["kind"] == "vague" and "clarify" not in one and one["retrieval"]["status"] == "ok"


def test_page_names_come_from_the_title_shape():
    S = lambda title: type("S", (), {"title": title, "url": "https://x", "relevance": 0.9})  # noqa: E731
    low = type("S", (), {"title": "Other: Notes", "url": "https://x", "relevance": 0.1})
    got = rk.page_names([S("Lumen Scan: A"), S("Lumen Scan: B"), S("Orbit Notify Overview"), S("Orbit Notify Retries"), S("Add Asset Feature"),
                         S("Add Asset Model Feature"), S("Plain Title"), low])
    assert {(g["subject"], g["detail"]) for g in got} == {("Lumen Scan", "documentation, 2 pages"), ("Orbit Notify", "documentation, 2 pages")}


def test_api_read_related_follows_the_subject(make):
    with make() as c:
        body = json.dumps({"user": "u1", "question": "how does it handle uploads (subject: Lumen Scan)"}).encode()
        ts = str(int(time.time()))
        j = c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp@example", "X-KB-Timestamp": ts,
                                                      "X-KB-Signature": sign(b"k", ts, body)}).json()
    assert j["related"]["code"] == [] and j["related"]["issues"] == [] and "owners" not in j["related"]


def test_a_dev_request_with_graph_hits_is_not_retried_and_the_analysis_is_asked_once(make, monkeypatch):
    def rewrite(*_):
        Count.rewrite += 1
        return f"other words {Count.rewrite}"
    monkeypatch.setattr(agentic, "_rewrite", rewrite)
    monkeypatch.setenv("KB_QUESTION_MODEL", "1")  # both opt-in extras on: the analysis must still be asked only once
    monkeypatch.setenv("KB_MODEL_SEARCHES", "1")
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [-5.0] * len(texts))  # graph passages rank low: thin evidence
    with make(llm=True, hosted_rerank=True) as c:
        d = ask(c, DEV, agentic=True)
        assert d["retrieval"]["status"] == "refused" and d["outcome"] == "existing_work_found" and d["related"]["code"]
        assert (Count.chat, Count.scores, Count.rewrite) == (2, 0, 0)  # searches + analysis once; no hosted re-rank; no retry
        Count.chat = Count.rewrite = 0
        # a subject nothing here is called filters nothing: the search without it finds pages, so no retry and no question
        d = ask(c, "i want to add a retry feature to my zeta service", agentic=True)
    assert len(d["passes"]) == 1 and Count.rewrite == 0 and Count.chat == 3  # the model-written searches, the analysis, the answer: once each
    assert d["retrieval"]["status"] == "ok" and not d.get("clarify")


def test_an_item_must_match_the_topic_as_well_as_the_subject(make):
    """The recorded request: the agent's skeleton commit and __init__.py files are on-subject and nothing to do with uploads."""
    with make() as c:
        d = ask(c, "i want to add a upload feature my intake agent")
    rel = d["related"]
    assert [x["file"] for x in rel["code"]] and "__init__.py" not in [x["file"] for x in rel["code"]]
    assert [x["label"] for x in rel["changes"]] == ["Read uploaded files by conversation"]  # not "Skeleton and search"


@pytest.mark.parametrize("q, kind", [("which file handles invoices in the intake agent", "locate"),
                                     ("I want to add invoices to the intake agent", "dev_request")])
def test_nothing_matches_the_topic_is_said_plainly(make, q, kind):
    with make() as c:
        d = ask(c, q)
    assert d["kind"] == kind and d["outcome"] == "nothing_found"
    assert d["related"] == {"code": [], "changes": [], "issues": []}
    assert d["nothing"] == "Nothing in the code or its history matches invoices for intake agent"
