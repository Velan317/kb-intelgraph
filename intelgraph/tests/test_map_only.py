"""Map only: by default no loader can store a body (page, ticket, commit, PR, review, chat, code comment), and nothing on
Databricks can turn it on. Each case loads one source with a body word ("SECRETBODY") and checks it is nowhere in the file."""
import json
import sqlite3
from pathlib import Path

from intelgraph import build, chat, cisources, code, confluence, github, gitlog, jira, link
from intelgraph.locate import locate
from intelgraph.store import Store

B = "SECRETBODY lies here"
ORBIT = Path(__file__).resolve().parents[2] / "eval" / "orbit"


def everything(db: Path) -> str:
    con = sqlite3.connect(db)
    out = [str(r) for t in ("nodes", "edges", "cards", "nodes_fts") for r in con.execute(f"SELECT * FROM {t}")]
    con.close()
    return "\n".join(out)


def load_each(s: Store) -> None:
    confluence.load(s, [{"id": "1", "title": "Retry policy", "spaceKey": "ORB", "body": {"storage": {"value": f"<p>{B} ORB-1</p>"}}}],
                    "https://kb.local", {"ORB"})
    jira.load(s, [{"key": "ORB-1", "fields": {"summary": "Retry ticket", "description": B}}], "https://kb.local")
    gitlog.load(s, [{"sha": "a" * 40, "subject": "Fix retry", "body": B, "author": "x", "date": "2026-01-01", "files": [], "refs": ""}],
                "r", {"ORB"})
    github.load(s, [{"number": 7, "title": "Retry PR", "body": B, "review_comments": [{"id": 1, "body": f"{B} ORB-1", "path": "a.py", "line": 3}]}],
                "r", {"ORB"})
    cisources.gerrit_load(s, [{"_number": 8, "subject": "Retry change", "inline_comments": {"a.py": [{"id": "c", "message": B, "line": 2}]},
                               "current_revision": "s", "revisions": {"s": {"commit": {"message": f"Retry change\n\n{B}"}}}}], "r", {"ORB"})
    s.add_node("file:r:a.py", "file", "a.py", text="a.py", repo="r", source_file="a.py")
    chat.load(s, [{"source": "slack", "channel": "dev", "id": "m1", "text": f"{B} about ORB-1 in a.py"}], {"ORB"})
    code.load(s, {"nodes": [{"id": "w", "label": f"Why: {B} (ORB-1)", "file_type": "rationale", "source_file": "a.py", "source_location": "L3"}],
                  "links": []}, Path("."), "r")
    link.run(s, {"ORB"})  # comment and message ticket links
    s.commit()


def test_every_source_is_map_only_by_default(tmp_path):
    s = Store(tmp_path / "g.db")
    load_each(s)
    assert not s.stores_content()
    s.close()
    assert "SECRETBODY" not in everything(tmp_path / "g.db")
    s = Store(tmp_path / "g.db")
    assert s.node("conf:1")["text"] == "Retry policy\nORB" and s.node("git:r:" + "a" * 12)["label"] == "Fix retry"
    assert s.node("code:r:w")["label"] == "rationale a.py:3" and s.edges(src="code:r:w", rel="mentions")  # link kept, comment gone
    assert s.node("msg:slack:dev:m1")["label"] == "message dev" and s.edges(src="msg:slack:dev:m1", rel="mentions")


def test_databricks_refuses_content_and_an_old_graph_is_stripped(tmp_path, monkeypatch):
    monkeypatch.setenv("INTELGRAPH_STORE_CONTENT", "1")
    s = Store(tmp_path / "g.db")  # the local opt-in
    load_each(s)
    s.put_vectors([("conf:1#1", "h", b"\0" * 4)])
    assert s.content and s.stores_content()
    s.close()
    monkeypatch.setenv("DATABRICKS_RUNTIME_VERSION", "client.2")  # job compute: no opt-in counts
    s = Store(tmp_path / "g.db", content=True)
    assert not s.content
    report = build.run(s, build.Args())  # the build strips a graph that was published with bodies
    assert report["content_stripped"] and not s.stores_content()
    s.close()
    assert "SECRETBODY" not in everything(tmp_path / "g.db") and b"SECRETBODY" not in (tmp_path / "g.db").read_bytes()


def test_sample_map_only_lists_every_page_and_space_with_its_link(tmp_path):
    s = Store(tmp_path / "g.db")
    r = build.run(s, build.Args(jira_url="https://kb.local", confluence_json=str(ORBIT / "pages.json"),
                                jira_json=str(ORBIT / "jira.json"), project_keys="ORB"))
    pages = [n for n in s.nodes(kind="page") if not n["attrs"].get("stub")]
    assert pages and r["confluence_pages_without_url"] == 0
    assert all(p["label"] and p["attrs"]["url"] and s.edges(src=p["id"], rel="in_space") for p in pages)
    assert s.node("space:ORBIT")["attrs"]["url"] == "https://kb.local/wiki/spaces/ORBIT"
    assert not s.stores_content()
    found = locate(s, "Orbit Notify Service Overview")["pages"]  # by title, with its link
    assert found[0]["url"].startswith("https://kb.local/wiki/") and {h["id"] for h in s.search("ORBIT")} >= {p["id"] for p in pages}
    bodies = [p["body"]["storage"]["value"] for p in json.loads((ORBIT / "pages.json").read_text())]
    dump = everything(tmp_path / "g.db")
    assert not any(line in dump for b in bodies for line in b.splitlines() if len(line) > 40)  # no body line is in the file


def test_headings_are_kept_as_map_data_and_a_long_one_is_dropped(tmp_path):
    long = "Why " + "x" * 130
    html = (f"<h2>Retry <strong>limits</strong></h2><p>{B}</p><h3>{long}</h3>"
            "<ac:structured-macro><ac:plain-text-body><![CDATA[# not a heading]]></ac:plain-text-body></ac:structured-macro>")
    s = Store(tmp_path / "g.db")
    confluence.load(s, [{"id": "1", "title": "Retry policy", "spaceKey": "ORB", "body": {"storage": {"value": html}}},
                        {"id": "2", "title": "Queues", "spaceKey": "ORB", "_links": {"webui": "/p/2"}, "body": {"storage": {"value": f"## Dead letters\n{B}\n```\n# code\n```"}}}],
                    "https://kb.local")
    s.commit()
    assert s.node("conf:1")["attrs"]["headings"] == [{"text": "Retry limits", "anchor": "Retry-limits"}]  # over-long one dropped, not cut
    assert s.node("conf:2")["attrs"]["headings"] == [{"text": "Dead letters", "anchor": "Dead-letters"}]
    assert not s.stores_content()
    hit = locate(s, "where do dead letters go")["pages"][0]
    assert hit["page_id"] == "2" and hit["section"] == {"text": "Dead letters", "anchor": "Dead-letters", "url": "https://kb.local/wiki/p/2#Dead-letters"}
    s.add_node("conf:3", "page", "P", text="P", headings=[{"text": long, "anchor": ""}] * 2 + [{"text": f"h{i}", "anchor": ""} for i in range(99)])
    assert [h["text"] for h in s.node("conf:3")["attrs"]["headings"]] == [f"h{i}" for i in range(60)]  # capped at 60
    s.db.execute("UPDATE nodes SET attrs=? WHERE id='conf:3'", (json.dumps({"headings": [{"text": long, "anchor": ""}]}),))
    assert s.stores_content() and s.strip_content() and s.node("conf:3")["attrs"]["headings"] == [] and not s.stores_content()
    s.close()
    dump = everything(tmp_path / "g.db")
    assert "SECRETBODY" not in dump and "x" * 130 not in dump and "not a heading" not in dump and "# code" not in dump


def test_code_comments_in_storage_are_never_headings_and_an_old_graph_drops_its_headings(tmp_path):
    html = ("<h2>Setup</h2><pre>\n# export KEY=abc\n</pre><code>\n# password is x\n</code>"
            '<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">sh</ac:parameter>'
            "<ac:plain-text-body><![CDATA[# run on prod]]></ac:plain-text-body></ac:structured-macro>\n# not markdown here\n")
    assert [h["text"] for h in confluence.headings(html)] == ["Setup"]
    assert [h["text"] for h in confluence.headings("## Steps\n```\n# code\n```")] == ["Steps"]  # a Markdown body keeps its rule
    s = Store(tmp_path / "g.db")
    s.add_node("conf:1", "page", "P", text="P", headings=[{"text": "export KEY=abc", "anchor": ""}])
    s.db.execute("DELETE FROM meta WHERE key='headings_rule'")  # as written before the rule existed
    s.commit()
    assert s.stores_content()  # it cannot vouch for those headings
    s.strip_content()
    assert s.node("conf:1")["attrs"]["headings"] == [] and not s.stores_content()
    s.close()
    assert "export KEY" not in everything(tmp_path / "g.db")
