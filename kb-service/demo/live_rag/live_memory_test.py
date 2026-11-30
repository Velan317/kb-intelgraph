"""Live test of episodic + semantic memory through the shared AgentKBLayer, with
every stage real: live Confluence (user's own token), bge embeddings,
cross-encoder re-ranker, local LLM (Ollama), the answer guard, then memory.

    cd demo/live_rag && ../../.venv/bin/python live_memory_test.py   # ollama serve must be running

Phase 1 asks gold-set questions (answerable + traps) and remembers each outcome.
Phase 2 recalls with *paraphrased* queries, so a hit needs semantic matching,
not shared words. Writes memory_test_report.json; prints pass/fail per check.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from kb.agent_kb_layer import AgentKBLayer  # noqa: E402
from kb.audit_log import HashChainLogger  # noqa: E402
from kb.generation import generate_answer  # noqa: E402
from kb.memory import MemoryStore  # noqa: E402
from kb.zerotrust.gateway import KBGateway  # noqa: E402
from kb.zerotrust.spiffe_id import parse_spiffe_id  # noqa: E402
from kb.zerotrust.svid import generate_trust_bundle, issue_leaf_svid  # noqa: E402

USER, OTHER = "demo-user@example.com", "someone-else@example.com"
TOKEN = Path.home() / ".kb-rag-demo" / "oauth.json"
GOLD = json.loads((Path(__file__).parent / "eval_set.json").read_text())
ASK = [q for q in GOLD["answerable"] if q["id"] in ("A01", "A02", "A03", "A05", "A06", "A08")] + \
      [q for q in GOLD["unanswerable"] if q["id"] in ("U01", "U02")]


def main() -> None:
    # Set here, not at import: pytest collects *_test.py and would flip the whole suite to the real model.
    os.environ.setdefault("KB_EMBEDDING_BACKEND", "local")
    state = REPO / "data" / "live_demo"
    audit = HashChainLogger(state / "memory_test_audit.jsonl")
    ca_cert, ca_key = generate_trust_bundle("kb.vkatos.internal")
    agent = issue_leaf_svid(parse_spiffe_id("spiffe://kb.vkatos.internal/agent/requirement-agent"), ca_cert, ca_key)[0]
    layer = AgentKBLayer(KBGateway([ca_cert], audit), audit, TOKEN.parent, memory=MemoryStore(audit=audit))
    own_token = layer._token_file(USER)  # the layer looks tokens up per user; point this user at the demo token
    if not own_token.exists():
        own_token.symlink_to(TOKEN)

    report: dict = {"asked": [], "checks": []}
    print("Phase 1: ask + remember")
    for item in ASK:
        t = time.perf_counter()
        ctx = asyncio.run(layer.read(agent, USER, item["q"]))
        answer = generate_answer(item["q"], [(s.label, s.title, s.text) for s in ctx.sources]) if ctx.status == "ok" else ""
        result = layer.guard(agent, answer, ctx)
        mem = layer.remember(agent, USER, item["q"], ctx, result)
        row = {"id": item["id"], "status": result.status, "answer": result.answer, **mem, "secs": round(time.perf_counter() - t, 1)}
        report["asked"].append(row)
        print(f"  {item['id']} {result.status:9} +{mem['facts_added']} facts  ({row['secs']}s)  {result.answer[:90]}")

    def check(name: str, ok: bool, detail) -> None:
        report["checks"].append({"check": name, "pass": ok, "detail": detail})
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        -> {detail}")

    def top_fact(q: str) -> str:
        hits = layer.recall(agent, USER, q, "facts", top_k=3)
        return hits[0]["fact"] if hits else ""

    print("\nPhase 2: recall with paraphrased queries")
    for q, needles in [
        ("how do we avoid charging a customer twice for one ride", ("idempot", "redis")),
        ("what store keeps the money ledger", ("postgresql",)),
        ("API to give a rider their money back", ("/payment/refund/initiate",)),
        ("backup SMS provider when the primary one is down", ("twilio",)),
        ("what happens to messages that keep failing to send", ("dead-letter", "dlq")),
        ("how long is a price estimate kept", ("3-minute", "3 minute", "three minute", "180")),
        # held out: not used when COSINE_GATE was calibrated
        ("what prevents a double charge", ("idempot", "redis")),
        ("which SQL database stores payment records", ("postgresql",)),
        ("how long are fare quotes valid in cache", ("3-minute", "3 minute", "three minute", "180")),
        ("after retries are exhausted where do notifications go", ("dead-letter", "dlq")),
    ]:
        fact = top_fact(q)
        check(f"semantic: '{q}'", any(n in fact.lower() for n in needles), fact or "(no fact)")

    for q in ("employee parental leave weeks", "kubernetes ingress certificate rotation",
              "how do riders rate their drivers", "vacation carry-over policy",  # held out
              "maximum refund a rider can get per day"):  # near miss: refunds are remembered, a limit is not
        hits = layer.recall(agent, USER, q, "facts")
        check(f"semantic, no false memory: '{q}'", not hits, [h["fact"] for h in hits] or "(nothing - gated)")

    eps = layer.recall(agent, USER, "did I already ask about refunds for disputed trips", "episodes", top_k=3)
    check("episodic: finds the earlier refund question", bool(eps) and eps[0]["question"] == ASK[2]["q"],
          [(e["question"], e["relevance"]) for e in eps])
    eps = layer.recall(agent, USER, "what did I ask about time off for new parents", "episodes", top_k=3)
    check("episodic: remembers a refused question as refused", bool(eps) and eps[0]["status"] == "refused",
          [(e["question"], e["status"], e["relevance"]) for e in eps])
    eps = layer.recall(agent, USER, "quarterly marketing budget", "episodes")
    check("episodic, no false memory: unrelated topic", not eps, [e["question"] for e in eps] or "(nothing - gated)")
    recent = layer._memory.search_episodes("requirement-agent", USER)
    check("episodic: newest-first listing", recent[0]["question"] == ASK[-1]["q"], [e["question"][:50] for e in recent[:3]])

    other = layer.recall(agent, OTHER, "what store keeps the money ledger", "facts") + \
        layer.recall(agent, OTHER, "refund", "episodes")
    check("isolation: another user sees none of it", not other, other or "(nothing)")

    audit.verify()
    log = (state / "memory_test_audit.jsonl").read_text()
    check("audit chain verifies and holds no question text", ASK[0]["q"] not in log, "chain OK")

    passed = sum(c["pass"] for c in report["checks"])
    print(f"\n{passed}/{len(report['checks'])} checks passed")
    (Path(__file__).parent / "memory_test_report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
