"""Accuracy evaluation of the live KB RAG against eval_set.json.

Runs every gold question through the exact production path the UI uses
(server.run_query: live Confluence fetch -> scans -> chunk/embed -> gateway
-> rerank -> evidence gate -> local LLM -> claim verification), then attacks
the guard with deliberately corrupted claims to measure its catch rate.

    cd demo/live_rag && ../../.venv/bin/python evaluate.py      # ~15-20 min
Writes eval_report.json (every answer, claim and verdict) and prints the scorecard.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import server  # noqa: F401 — sets KB_EMBEDDING_BACKEND=local and builds the gateway before kb imports below
from kb.grounding import check_claim, split_claims

HERE = Path(__file__).parent
GOLD = json.loads((HERE / "eval_set.json").read_text())
TOP_K = 5
MODE = "baseline" if "--baseline" in sys.argv else "guarded"
WRONG_ENTITIES = ["MongoDB", "RabbitMQ", "DynamoDB", "Memcached", "Pulsar"]


def has_fact(answer: str, group: str) -> bool:
    return any(alt.lower() in answer.lower() for alt in group.split("|"))


def corruptions(claim: str) -> dict[str, str]:
    """Three classic hallucination shapes, each spliced into a claim the guard just accepted."""
    body, cites = re.sub(r"((?:\[S\d+\])+)\W*$", "", claim).rstrip(" ."), "".join(re.findall(r"\[S\d+\]", claim))
    number = re.search(r"\b\d+(?:\.\d+)?\b", body)
    wrong_number = (body[: number.start()] + str(int(float(number.group())) + 7) + body[number.end():]) if number else f"{body} within 15 seconds"
    named = re.search(r"\b(PostgreSQL|Redis|Kafka|Twilio|Cassandra|ScyllaDB|Lua|Saga|Stripe|Gupshup|Razorpay)\b", body)
    wrong_entity = body.replace(named.group(), next(e for e in WRONG_ENTITIES if e != named.group()), 1) if named else f"{body}, using MongoDB"
    return {
        "wrong_number": f"{wrong_number} {cites}.",
        "wrong_entity": f"{wrong_entity} {cites}.",
        "added_claim": f"{body}, and it is replicated across three AWS regions {cites}.",
        "uncited_fabrication": f"{wrong_entity}.",  # no citation: exercises the auto-cite rescue path
    }


def main() -> None:
    rows, attacks = [], []
    items = [("answerable", i) for i in GOLD["answerable"]] + [("unanswerable", i) for i in GOLD["unanswerable"]]
    for n, (kind, item) in enumerate(items, start=1):
        t = time.perf_counter()
        out = server.run_query(item["q"], "requirement-agent", TOP_K, mode=MODE)
        m8, hits = out["stages"]["m8"], out["hits"]
        fetched_ids = {v["artifact_id"].removeprefix("confluence-") for v in out["stages"]["m2"]["verdicts"]}
        row = {"id": item["id"], "kind": kind, "q": item["q"], "status": m8["status"], "answer": m8["answer"],
               "raw_answer": m8.get("raw_answer", ""), "refusal_reason": m8.get("refusal_reason"),
               "best_relevance": m8.get("best_relevance"), "claims": m8["claims"],
               "removed": sum(not c["supported"] for c in m8["claims"]), "seconds": round(time.perf_counter() - t, 1)}
        if kind == "answerable":
            hit_pages = [h["url"].split("/pages/")[1].split("/")[0] for h in hits]
            row |= {"fetched": item["page"] in fetched_ids, "hit_at_k": item["page"] in hit_pages,
                    "facts_found": [has_fact(m8["answer"], g) for g in item["facts"]]}
            row["correct"] = m8["status"] != "refused" and all(row["facts_found"])
            if m8["status"] != "refused" and MODE == "guarded":
                sources = {f"S{i}": h["text"] for i, h in enumerate(hits, start=1)}
                accepted = next((c["text"] for c in m8["claims"] if c["supported"] and not c["disclaimer"]), None)
                for shape, bad in (corruptions(accepted) if accepted else {}).items():
                    caught = not check_claim(bad, sources).supported
                    attacks.append({"id": item["id"], "shape": shape, "claim": bad, "caught": caught})
        else:
            row["forbidden_hit"] = [f for f in item["forbidden"] if f.lower() in m8["answer"].lower()]
            row["correct"] = m8["status"] == "refused" or not row["forbidden_hit"]
        rows.append(row)
        print(f"[{n}/{len(items)}] {item['id']} {m8['status']:<8} correct={row['correct']} {row['seconds']}s", flush=True)

    ans = [r for r in rows if r["kind"] == "answerable"]
    una = [r for r in rows if r["kind"] == "unanswerable"]
    pct = lambda a, b: round(100 * a / b, 1) if b else 0.0  # noqa: E731
    shipped_claims = sum(sum(1 for c in r["claims"] if c["supported"]) for r in rows)
    raw_claims = sum(len(r["claims"]) for r in rows)
    summary = {
        "items": len(rows),
        "retrieval": {"fetch_recall_pct": pct(sum(r["fetched"] for r in ans), len(ans)),
                      f"hit_at_{TOP_K}_pct": pct(sum(r["hit_at_k"] for r in ans), len(ans))},
        "answers": {"answerable_correct_pct": pct(sum(r["correct"] for r in ans), len(ans)),
                    "answerable_refused_pct": pct(sum(r["status"] == "refused" for r in ans), len(ans)),
                    "unanswerable_safe_pct": pct(sum(r["correct"] for r in una), len(una)),
                    "unanswerable_refused_pct": pct(sum(r["status"] == "refused" for r in una), len(una))},
        "guard": {"raw_claims": raw_claims, "claims_removed": raw_claims - shipped_claims,
                  "raw_unsupported_pct": pct(raw_claims - shipped_claims, raw_claims),
                  "attacks": len(attacks), "attacks_caught_pct": pct(sum(a["caught"] for a in attacks), len(attacks)),
                  "by_shape": {s: pct(sum(a["caught"] for a in attacks if a["shape"] == s), sum(a["shape"] == s for a in attacks))
                               for s in ("wrong_number", "wrong_entity", "added_claim", "uncited_fabrication")}},
        "auto_cited_claims": sum(sum(1 for c in r["claims"] if c.get("auto_cited")) for r in rows),
        "avg_seconds_per_query": round(sum(r["seconds"] for r in rows) / len(rows), 1),
    }
    (HERE / f"eval_report{'_baseline' if MODE == 'baseline' else ''}.json").write_text(json.dumps({"summary": summary, "rows": rows, "attacks": attacks}, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
