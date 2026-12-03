"""Replay the escalation set (5) and the orbit set (20) through the real AgentKBLayer with a fake fetch, without a
Confluence sign-in, to see what page trust changes.

    PYTHONPATH=kb-service/src:intelgraph/src KB_EMBEDDING_BACKEND=hash python eval/orbit/trust_replay.py OUT.json [--llm]

Pages: eval/orbit/pages.json (the export; it already holds the three messy pages and the generated page).
The fake fetch hands the layer the 5 pages whose words overlap the question most, a stand-in for the graph +
search pick. "before" runs the same read with the trust step switched off. Without --llm only the evidence is
compared (which pages supplied passages): not an accuracy number. With --llm (KB_LLM set) the answer is written
and guarded as in live.py. Loads the local cross-encoder: run it through ~/Projects/kb-intelgraph-eval/runlock.sh.
"""
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
os.environ.setdefault("KB_POLICY_PATH", str(ROOT / "kb-service/data/zerotrust_policy.json"))
os.environ.setdefault("KB_NONINTERACTIVE", "1")
from kb import agent_kb_layer, generation  # noqa: E402
from kb.agent_kb_layer import AgentKBLayer  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402
from kb.zerotrust.gateway import KBGateway  # noqa: E402
from kb.zerotrust.spiffe_id import parse_spiffe_id  # noqa: E402
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid  # noqa: E402

PAGES = [{"id": p["id"], "title": p["title"], "url": f"https://example.invalid/{p['id']}", "body": p["body"]["storage"]["value"]}
         for p in json.loads((HERE / "pages.json").read_text())]
WORDS = lambda t: set(re.findall(r"[a-z0-9]{3,}", t.lower()))  # noqa: E731


async def fetch(question, max_pages, token_file):
    q = WORDS(question)
    ranked = sorted(PAGES, key=lambda p: -len(q & WORDS(p["title"] + " " + p["body"])))
    return {"pages": ranked[:5]}


def build(tmp):
    ca, key = generate_trust_bundle("kb.vkatos.internal")
    audit = HashChainLogger(Path(tmp) / "audit.jsonl")
    layer = AgentKBLayer(KBGateway([ca], audit), audit, Path(tmp) / "tokens", fetch=fetch)
    return layer, issue_leaf_svid(parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent"), ca, key)[0]


async def one(layer, cert, q, llm):
    ctx = await layer.read(cert, "replay", q["question"])
    r = {"id": q["id"], "status": ctx.status, "reason": ctx.refusal_reason, "withheld": [w["title"] for w in ctx.withheld], "pages": list(dict.fromkeys(s.title for s in ctx.sources)),
         "passages": [[s.title, s.relevance, s.trust] for s in ctx.sources],
         "set_aside": [{"title": a["title"], "reasons": a["reasons"]} for a in ctx.set_aside], "trust_note": ctx.trust_note,
         "right_page": q.get("title") in [s.title for s in ctx.sources] if q.get("title") else None}
    if llm and ctx.status == "ok":
        ans = await asyncio.to_thread(generation.generate_answer, q["question"], [(s.label, s.title, s.text) for s in ctx.sources])
        g = await asyncio.to_thread(layer.guard, cert, ans, ctx)
        final = (g.answer or "").lower()
        r |= {"answer": g.answer, "guard": g.status, "correct": bool(q.get("facts")) and all(f.lower() in final for f in q["facts"]),
              "wrong_value": [w for w in q.get("wrong", []) if w.lower() in final]}
    elif llm:
        r |= {"answer": "", "guard": "refused", "correct": False, "wrong_value": []}
    return r


async def main(out, llm):
    sets = {"escalation": json.loads((HERE / "escalation_questions.json").read_text())["items"],
            "orbit": json.loads((HERE / "questions.json").read_text())["items"]}
    result = {}
    with tempfile.TemporaryDirectory() as tmp:
        layer, cert = build(tmp)
        real = agent_kb_layer.arbitrate
        for mode in ("before", "after"):
            agent_kb_layer.arbitrate = (lambda s, p, g: (s, [], "")) if mode == "before" else real
            for name, items in sets.items():
                # model answers: escalation before and after, orbit after only
                use_llm = llm and (name == "escalation" or mode == "after")
                result[f"{name}-{mode}"] = [await one(layer, cert, q, use_llm) for q in items]
                print(name, mode, flush=True)
    Path(out).write_text(json.dumps(result, indent=1))


asyncio.run(main(sys.argv[1], "--llm" in sys.argv))
