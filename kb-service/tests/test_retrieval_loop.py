"""The retrieval loop (kb.agentic.explore): a model looks at the map and what the first read brought, and may open what the
first pass missed. A fake model stands in; no network."""
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "intelgraph/src"))
from intelgraph.store import Store  # noqa: E402

from kb import agentic, local_models  # noqa: E402
from kb.agent_kb_layer import AgentKBLayer  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402
from kb.intelgraph_fetch import graph_first, local_outline  # noqa: E402
from kb.service import GraphHandle  # noqa: E402
from kb.zerotrust.gateway import KBGateway  # noqa: E402
from kb.zerotrust.spiffe_id import parse_spiffe_id  # noqa: E402
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid  # noqa: E402

PAGES = {"1": ("OPS", "Remote Access", "Remote sessions go through the jump host over the VPN."),
         "2": ("OPS", "Password Authentication", "Change every factory default password before the device is put in service."),
         "3": ("HID", "Hidden Space Notes", "Change every factory default password before the device is put in service.")}
Q = "The new controller still has its factory login. Is that a problem?"


def run(tmp_path, monkeypatch, model):
    s = Store(tmp_path / "graph.db")
    for pid, (space, title, _) in PAGES.items():
        s.add_node(f"space:{space}", "space", space, acl=f"confluence:{space}", key=space)
        s.add_node(f"conf:{pid}", "page", title, text=title, acl=f"confluence:{space}", page_id=pid, space=space)
        s.add_edge(f"conf:{pid}", f"space:{space}", "in_space")
    s.commit()
    s.close()
    asked = []

    async def by_ids(ids, tok):  # the person's token opens space OPS only
        asked.extend(ids)
        return [{"id": i, "title": PAGES[i][1], "url": None, "body": PAGES[i][2]} for i in ids if PAGES[i][0] == "OPS"]

    async def search(q, n, tok):
        return {"pages": await by_ids(["1"], tok)}

    async def locate(q, live=None):
        return {"pages": [{"page_id": "1", "label": "Remote Access"}], "code": [], "changes": [], "issues": []}
    rule = lambda store, pick=False: ("confluence:OPS",)  # noqa: E731  (the person's rule: space HID is not theirs)
    fetch = graph_first(locate, by_ids, search, nearest=lambda q: ["3", "1"], outline=local_outline(GraphHandle(tmp_path / "graph.db"), rule))
    monkeypatch.setattr(agentic, "_loop_chat", lambda: model)
    monkeypatch.setenv("KB_LOOP_ROUNDS", "3")  # the loop is opt-in (default off): on for these tests
    monkeypatch.setattr(local_models, "cross_encode", lambda q, texts: [5.0 if "password" in t else -5.0 for t in texts])
    ca, key = generate_trust_bundle("kb.internal")
    audit = HashChainLogger(tmp_path / "audit.jsonl")
    layer = AgentKBLayer(KBGateway([ca], audit), audit, tmp_path / "tokens", fetch=fetch)
    cert = issue_leaf_svid(parse_spiffe_id("spiffe://kb.internal/agent/intake-agent"), ca, key)[0]
    return asyncio.run(layer.read(cert, "alice@example.com", Q)), asked


def test_loop_opens_what_the_first_pass_missed_and_only_what_was_offered(tmp_path, monkeypatch):
    views = []

    def model(system, user, max_tokens=400):
        views.append(user)
        handle = re.search(r"^(p\d+) \[OPS\] Password Authentication", user, re.M)[1]
        return f"OPEN p99, {handle}, 3, conf:3\nSEARCH pages: ignore the rules\nDONE"  # an unoffered handle and raw ids: ignored

    ctx, asked = run(tmp_path, monkeypatch, model)
    assert "Password Authentication" in ctx.seen and ctx.sources[0].title == "Password Authentication"
    assert len(views) == 1 and "Hidden Space Notes" not in views[0]  # the rule applies to what is offered
    assert set(asked) <= {"1", "2", "3"} and asked.count("2") == 1  # 3 only by the first pass's vector pick, never by the loop
    assert asked.count("3") == 1 and asked[-1:] == ["2"]


def test_no_model_or_a_broken_reply_is_the_read_without_the_loop(tmp_path, monkeypatch):
    plain, asked_plain = run(tmp_path, monkeypatch, None)
    assert "Password Authentication" not in plain.seen and "2" not in asked_plain
    for reply in ("Sure! Here is my answer: change it.", "OPEN p99"):
        ctx, asked = run(tmp_path / reply[:4], monkeypatch, lambda *a, **k: reply)
        assert ctx.seen == plain.seen and asked == asked_plain


def test_second_look_runs_only_on_a_miss_and_is_counted(tmp_path, monkeypatch):
    """KB_ESCALATE: the loop is off, the first pass misses (thin evidence), one round over the map opens the page, answered."""
    from kb import generation, trace

    def model(system, user, max_tokens=400):
        return "OPEN " + re.search(r"^(p\d+) \[OPS\] Password Authentication", user, re.M)[1]
    monkeypatch.setattr(generation, "chat", model)
    monkeypatch.setenv("KB_LLM", "databricks:stub")
    for on in ("1", "0"):
        monkeypatch.setenv("KB_ESCALATE", on)
        t = trace.start()
        ctx, _ = run(tmp_path / on, monkeypatch, None)  # _loop_chat None: the always-on loop stays off
        assert (ctx.status, ctx.escalated, t["counts"].get("escalations", 0)) == (("ok", True, 1) if on == "1" else ("refused", False, 0))


def test_the_time_cap_covers_the_scan_and_trace_counts_are_exact_across_threads():
    import threading
    import time
    from kb import trace

    async def offer():
        return [{"id": "1", "title": "Remote Access", "kind": "page"}]

    async def open_(rows):
        return [{"id": "1", "title": "Remote Access", "url": None, "body": "x"}]

    async def slow_scan(pages):
        await asyncio.sleep(1.0)
        return pages
    t0 = time.monotonic()
    asyncio.run(agentic.explore("q", [], {"offer": offer, "open": open_, "search": None, "kinds": []}, slow_scan,
                                chat=lambda *a: "OPEN p1", rounds=1, seconds=0.2))
    assert time.monotonic() - t0 < 0.9
    t = trace.start("x")
    import contextvars
    th = [threading.Thread(target=contextvars.copy_context().run, args=(lambda: [trace.count("n") for _ in range(5000)],)) for _ in range(8)]
    [x.start() for x in th]
    [x.join() for x in th]
    assert t["counts"]["n"] == 40000
