"""Scored test set of requests, run in process through the real service code.

  python eval/requests/score.py --reranker standin                 # word-overlap stand-in, no model: what CI uses on push
  python eval/requests/score.py --reranker local                   # the real local cross-encoder (loads a model)
  python eval/requests/score.py --reranker llm --answer            # hosted model re-ranks and writes + guards the answer
  ... --embed local                                                # real bge-small embeddings, graph index and question time
  ... --map-only                                                   # build the graph as Databricks does: no bodies, no passage vectors

Pages are served through the production path: the graph's candidate search (built from the same pages) fused with a keyword
search standing in for CQL, fetched by id. fetch_recall: an expected page among the pages fetched before re-ranking.

--root <repo> scores another checkout of this repository (its kb-service/src, intelgraph/src, orbit-notify, eval/orbit);
the fixtures and this script always come from the checkout they live in. Exit 1 when any request is answered from a page of
another product (wrong_product) or the pass rate is under --min-pass. Reads the pages from files: no Confluence, no sign-in.
Run from anywhere with the service's Python (kb-service venv); the sample graph is built with --graph-python (default: this
Python if it has graphify, else <this repo>/.venv/graph/bin/python). Details: eval/requests/README.md
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
MY_REPO = HERE.parents[1]
KEY = "request-scoring-key"
GATE = 0.30  # kb.grounding.EVIDENCE_GATE
WORDS = re.compile(r"[a-z0-9]{4,}")
STOP = {"what", "which", "that", "this", "does", "with", "have", "from", "will", "before", "much", "many", "long", "their", "than", "give"}
NOT_COVERED = re.compile(r"not (covered|documented|mentioned|found|described)|no (page|pages|document|documentation|source|sources|evidence)|"
                         r"(does|do) not (cover|contain|mention|describe|document)|nothing (about|on|in)|cannot (find|answer)|no information", re.I)
RELATED_SKIP = ("retrieval", "draft", "final", "passes")  # the evidence and the written answer: not "related items shown"


def overlap_logits(query, passages):
    """Same stand-in as eval/regression/test_answers.py: weighted word overlap, scaled to a logit."""
    stems = [{w[:5] for w in WORDS.findall(p.lower())} for p in passages]
    q = {w[:5] for w in WORDS.findall(query.lower()) if w not in STOP}
    weight = {w: math.log(1 + len(passages) / max(1, sum(w in st for st in stems))) for w in q}
    total = sum(weight.values()) or 1.0
    return [12.0 * sum(weight[w] for w in q & st) / total - 6.0 for st in stems]


def build_graph(root: Path, pages: Path, out: Path, graph_python: str, embed: bool = False, map_only: bool = False,
                pages_only: bool = False) -> None:
    """pages_only (--pages): a graph of the pages alone, no code repository and no tickets."""
    jira = root / "eval/orbit/jira.json"
    cmd = [graph_python, "-c", "import sys; from intelgraph.cli import main; sys.exit(main(sys.argv[1:]))", "--db", str(out), "build",
           *([] if pages_only else ["--repo", f"orbit-notify={root / 'orbit-notify'}"]), "--confluence-json", str(pages)]
    if jira.exists() and not pages_only:
        cmd += ["--jira-json", str(jira), "--project-keys", "ORB"]
    os.environ.pop("INTELGRAPH_STORE_CONTENT", None)
    if not map_only:  # the fictional sample keeps its bodies unless asked to build as Databricks does (local opt-in, see intelgraph/store.py)
        os.environ["INTELGRAPH_STORE_CONTENT"] = "1"
    env = {**os.environ, "PYTHONPATH": str(root / "intelgraph/src"), **({"INTELGRAPH_EMBED": "local"} if embed else {})}
    done = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if done.returncode or not out.exists():
        sys.exit(f"graph build failed: {done.stderr[-600:]}")
    if embed and subprocess.run([graph_python, "-c", "import fastembed"], capture_output=True).returncode:
        # The graph's Python has Graphify but no fastembed, so the build above wrote no meaning vectors (silently). Write them
        # here with the same intelgraph code and model, as the build would (the deployed job installs intelgraph[embed]).
        sys.path.insert(0, str(root / "intelgraph/src"))
        os.environ["INTELGRAPH_EMBED"] = "local"
        from intelgraph import embed as vectors
        from intelgraph.store import Store
        store = Store(out)
        print("graph vectors:", vectors.build_vectors(store))
        store.commit()
        store.close()


def clarifies(ask: dict) -> bool:
    """The console's own labels: outcome `needs_clarification`, with the question in `clarify`."""
    return ask.get("outcome") == "needs_clarification" or bool(ask.get("clarify"))


def related_blob(ask: dict) -> str:
    return json.dumps({k: v for k, v in ask.items() if k not in RELATED_SKIP}, ensure_ascii=False).lower()


def expand(titles: list[str], products: dict) -> set[str]:
    return {t for x in titles for t in (products.get(x[8:], []) if x.startswith("product:") else [x])}


def judge(req: dict, products: dict, read: dict | None, ask: dict, answer_mode: bool, known: set[str]) -> list[str]:
    """Failure types for one request; empty = pass."""
    ctx = read["context"] if read else ask["retrieval"]
    status = ctx.get("status")
    titles = {s["title"] for s in ctx.get("sources", [])}
    bad = expand(req.get("must_not_pages", []), products)
    fails = []
    final = ask.get("final") or {}
    cited_titles = set()
    if answer_mode and final.get("answer"):  # a page cited by a sentence of the written answer
        labels = {s["label"]: s["title"] for s in ask["retrieval"]["sources"]}
        cited_titles = {labels.get(m) for m in re.findall(r"\[(S\d+)\]", final["answer"])} - {None}
        titles |= cited_titles
    # a passage under the evidence gate is listed with its low score but is not evidence: only gate-passing sources, and pages the answer cites, count
    strong = {s["title"] for s in ctx.get("sources", []) if s.get("relevance") is None or s["relevance"] >= GATE} | cited_titles
    if strong & bad:
        fails.append("wrong_product")
    refused = status != "ok" or not titles
    if req["kind"] in ("dev_request", "locate"):  # the answer is the lists the console shows; pages are context, so their absence is not a refusal
        refused = refused or ask.get("outcome") in ("nothing_found", "needs_clarification")
    elif ask.get("outcome") == "needs_clarification":
        refused = True
    if answer_mode and req["kind"] == "doc_question":
        refused = refused or final.get("status") not in ("answered", "partial") or bool(NOT_COVERED.search(final.get("answer") or ""))
    exp = req["expect"]
    if exp == "answer":
        if refused:
            fails.append("refused_but_answerable")
        elif not titles & set(req["pages"]) and not titles - known and "wrong_product" not in fails:  # graph passages (code, commits, tickets) carry their own titles
            fails.append("missed_page")
        if req.get("related") and not refused:
            blob = related_blob(ask)
            if not all(any(a.lower() in blob for a in group) for group in req["related"]):
                fails.append("missing_related")
    elif exp == "refuse":
        if not refused:
            fails.append("should_refuse_but_answered")
    elif exp == "clarify" and not clarifies(ask):
        fails.append("no_clarifying_question")
    return fails


def judge_turn(turn: dict, products: dict, ask: dict, answer_mode: bool, known: set[str]) -> list[str]:
    """One conversation turn. expect answer | refuse | clarify as judge(); chat: a capability reply, nothing read; continue:
    our question back was answered and the request went on (not asked again); any: only carried and wrong product count."""
    conv, exp = ask.get("conversation") or {}, turn["expect"]
    fails = judge({**turn, "expect": exp if exp in ("answer", "refuse", "clarify") else "none"}, products, None, ask, answer_mode, known)
    if exp == "chat" and (ask.get("outcome") != "chat" or ((ask.get("trace") or {}).get("counts") or {}).get("live_calls")):
        fails.append("no_chat_reply")
    if exp == "continue" and (clarifies(ask) or not conv.get("resolved")):
        fails.append("question_back_not_continued")
    if "carried" in turn and bool(conv.get("followup")) != turn["carried"]:
        fails.append("carried_wrong" if turn["carried"] else "carried_when_new")
    return fails


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="score.py")
    ap.add_argument("--root", type=Path, default=Path(os.environ.get("KB_REPO_ROOT", MY_REPO)), help="repository checkout to score")
    ap.add_argument("--reranker", choices=("standin", "local", "llm"), default="standin")
    ap.add_argument("--answer", action="store_true", help="a hosted model writes the answer and the guard checks it (KB_LLM=databricks:<endpoint>)")
    ap.add_argument("--endpoint", default="databricks-qwen3-next-80b-a3b-instruct")
    ap.add_argument("--requests", type=Path, default=HERE / "requests.json")
    ap.add_argument("--min-pass", type=float, default=0.0, help="exit 1 when the pass rate is below this (0-1)")
    ap.add_argument("--allow-model-failures", action="store_true", help="exit 0 even when some model calls failed (default: exit 1)")
    ap.add_argument("--only", help="comma list of request ids or kinds to run")
    ap.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "kb-requests-results.json", help="results file (default: the temp dir)")
    ap.add_argument("--graph-python", help="Python that has intelgraph's dependencies (graphify)")
    ap.add_argument("--embed", choices=("hash", "local"), default="hash", help="local: bge-small for the graph index and the passages")
    ap.add_argument("--map-only", action="store_true", help="graph without page/ticket/commit bodies or passage vectors, as on Databricks")
    ap.add_argument("--pages", type=Path, help="another corpus (pages.json in the eval/orbit shape) in place of the sample pages; no code, no tickets")
    ap.add_argument("--conversations", type=Path, help="score multi-turn conversations (eval/requests/conversations.json) instead of --requests")
    args = ap.parse_args(argv)
    root = args.root.resolve()
    gp = args.graph_python
    if not gp:
        gp = sys.executable if subprocess.run([sys.executable, "-c", "import graphify"], capture_output=True).returncode == 0 \
            else str(MY_REPO / ".venv/graph/bin/python")
    spec = json.loads((args.conversations or args.requests).read_text())
    if args.conversations:  # one scored row per turn; a conversation's turns run in order, so --only picks whole conversations
        spec["requests"] = [{"id": f"{c['id']}.{n}", "conv": c["id"], "kind": "doc_question", "request": t.get("say", ""), **t}
                            for c in spec["conversations"] for n, t in enumerate(c["turns"], 1)]
    page_files = [args.pages.expanduser()] if args.pages else [root / "eval/orbit/pages.json", HERE / "pages_extra.json"]
    known = {p["title"] for f in page_files for p in json.loads(f.read_text())}  # Confluence page titles
    reqs = spec["requests"]
    if args.only:
        want = set(args.only.split(","))
        reqs = [r for r in reqs if r["id"] in want or r["kind"] in want or r.get("conv") in want]

    work = Path(tempfile.mkdtemp(prefix="kb-requests-"))
    pages = work / "pages.json"  # both page files served as one knowledge base
    pages.write_text(json.dumps([p for f in page_files for p in json.loads(f.read_text())]))
    data = work / "data"
    data.mkdir()
    build_graph(root, pages, data / "graph.db", gp, args.embed == "local", args.map_only, pages_only=bool(args.pages))

    sys.path[:0] = [str(root / "kb-service/src"), str(root / "intelgraph/src")]
    env = {"KB_DEMO_PAGES": str(pages), "KB_EMBEDDING_BACKEND": args.embed, "KB_NONINTERACTIVE": "1", "KB_POLICY_PATH": str(root / "kb-service/data/zerotrust_policy.json"),
           "KB_MODEL_CACHE": os.environ.get("KB_MODEL_CACHE", str(Path.home() / ".cache/kb-models"))}
    jira = root / "eval/orbit/jira.json"
    if jira.exists() and not args.pages:  # the live ticket text search's stand-in reads the tickets at question time (kb.service._demo_tickets)
        env["KB_DEMO_JIRA"] = str(jira)
    os.environ.pop("KB_DEMO_JIRA", None)
    for k, v in env.items():
        os.environ[k] = v
    for k in ("DATABRICKS_APP_NAME", "KB_LLM", "KB_RERANKER"):
        os.environ.pop(k, None)
    if args.reranker == "llm":
        os.environ["KB_RERANKER"] = f"llm:{args.endpoint}"
    if args.answer:
        os.environ["KB_LLM"] = f"databricks:{args.endpoint}"
    from fastapi.testclient import TestClient

    from kb import local_models
    from kb.service import Config, create_app, sign
    if args.reranker != "local":  # llm mode: the local model only adds a tenth of the score; the stand-in keeps the run model-free
        local_models.cross_encode = overlap_logits
    cfg = Config({"KB_SIGNING_KEY": KEY, "KB_DATA_DIR": str(data), "KB_RATE_AGENT_PER_MIN": "0", "KB_RATE_USER_PER_MIN": "0", "KB_AGENT_PRINCIPALS": json.dumps({"sp-req@example": "intake-agent"})})
    results = []
    with TestClient(create_app(cfg)) as c:
        ME = {"X-Forwarded-Email": "scorer@example", "X-KB-Console": "1"}
        person = lambda r: ME | {"X-Forwarded-Email": f"person-{r.get('as', 'a')}@example"}  # noqa: E731
        last_conv = None
        for r in reqs:
            t0, err, read, ask = time.time(), None, None, {}
            if r.get("action") == "sign_out":
                c.post("/console/api/sign-out", headers=person(r))
                continue
            try:
                if r.get("conv"):  # a conversation turn: always the console, as person a or b; a new conversation on its first turn
                    resp = c.post("/console/api/ask", json={"question": r["request"], "new": r["conv"] != last_conv}, headers=person(r))
                    last_conv = r["conv"]
                    resp.raise_for_status()
                    ask = resp.json()
                    fails = judge_turn(r, spec.get("products", {}), ask, args.answer, known)
                else:
                    if not args.answer:  # the agent contract: signed read
                        body, ts = json.dumps({"user": "scorer", "question": r["request"]}).encode(), str(int(time.time()))
                        resp = c.post("/api/read", content=body, headers={"X-Forwarded-Email": "sp-req@example", "X-KB-Timestamp": ts,
                                                                          "X-KB-Signature": sign(KEY.encode(), ts, body, "")})
                        resp.raise_for_status()
                        read = resp.json()
                    resp = c.post("/console/api/ask", json={"question": r["request"], "new": True}, headers=ME)  # standalone; kinds, related items, the written answer
                    resp.raise_for_status()
                    ask = resp.json()
                    fails = judge(r, spec.get("products", {}), read, ask, args.answer, known)
            except Exception as exc:  # one broken request must not hide the others
                err, fails = f"{type(exc).__name__}: {str(exc)[:200]}", ["error"]
            ctx = read["context"] if read else ask.get("retrieval", {})
            final = ask.get("final") or {}
            counts = ((read or ask).get("trace") or {}).get("counts")  # the request's own trace: the agent's read, else the console's
            seen = set(ctx.get("seen", [])) if read else None  # every page and graph item fetched (the agent read only: the console never lists them)
            results.append({"id": r["id"], "kind": r["kind"], "expect": r["expect"], "request": r["request"], "pass": not fails, "fails": fails,
                            "status": ctx.get("status"), "refusal": ctx.get("refusal_reason") or ctx.get("refusal"), "sources": sorted({s["title"] for s in ctx.get("sources", [])}),
                            "relevance": {s["title"]: s.get("relevance") for s in ctx.get("sources", []) if s.get("relevance") is not None},
                            "answer_status": final.get("status"), "answer": final.get("answer"),
                            "detected_kind": ask.get("kind"), "outcome": ask.get("outcome"),
                            "related": {k: len(v) for k, v in (ask.get("related") or {}).items()}, "error": err, "seconds": round(time.time() - t0, 1),
                            "model_calls": (ask.get("tokens") or {}).get("calls"), "tokens_in": (ask.get("tokens") or {}).get("in"),
                            "trace": counts,
                            "fetched": bool(seen & set(r["pages"])) if r.get("pages") and seen is not None else None,
                            "fetched_related": all(any(a.lower() in " ".join(seen).lower() for a in g) for g in r["related"]) if r.get("related") and seen is not None else None})
    total = len(results)
    passed = sum(r["pass"] for r in results)
    by_kind = {k: [sum(r["pass"] for r in results if r["kind"] == k), sum(r["kind"] == k for r in results)] for k in sorted({r["kind"] for r in results})}
    by_fail = Counter(f for r in results for f in r["fails"])
    recall = [r["fetched"] for r in results if r["fetched"] is not None]
    recall_rel = [r["fetched_related"] for r in results if r["fetched_related"] is not None]
    def avg(key):  # per request, over the requests whose trace has the count (None: none has it)
        vals = [r["trace"][key] if key in (r["trace"] or {}) else r.get(key) for r in results]
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 2) if vals else None
    cost = {"live_calls": avg("live_calls"), "model_calls": avg("model_calls"), "seconds": avg("seconds")}
    failures = sum((r["trace"] or {}).get("model_failures", 0) for r in results)
    summary = {"mode": f"reranker={args.reranker}{' +answer' if args.answer else ''} embed={args.embed}{' map-only' if args.map_only else ''}", "root": root.name, "when": time.strftime("%Y-%m-%d %H:%M"),
               "total": total, "passed": passed, "pass_rate": round(passed / total, 3) if total else 0.0, "by_kind": by_kind,
               "failures": dict(by_fail), "wrong_product": by_fail["wrong_product"],
               "fetch_recall": [sum(recall), len(recall)], "fetch_recall_related": [sum(recall_rel), len(recall_rel)],
               "per_request": cost, "model_failures": failures}
    args.out.write_text(json.dumps({"summary": summary, "results": results}, indent=1, ensure_ascii=False))
    for r in results:
        print(f"{r['id']} {'PASS' if r['pass'] else 'FAIL'} [{r['kind']:<12}] {r['request'][:58]:<58} {','.join(r['fails']) or '-'}"
              + (f"  <- {r['sources'][:2]}" if r["fails"] and r["sources"] else ""))
    print(f"\nresults: {args.out}\n{summary['mode']}: {passed}/{total} passed ({summary['pass_rate']:.0%}); wrong_product={summary['wrong_product']}")
    print(f"fetch_recall (expected page among pages fetched, before re-ranking; n/a on console-only runs): {sum(recall)}/{len(recall)}; "
          f"related items among graph items fetched: {sum(recall_rel)}/{len(recall_rel)}")
    print("by kind: " + ", ".join(f"{k} {a}/{b}" for k, (a, b) in by_kind.items()))
    print("failure types: " + (", ".join(f"{k} {v}" for k, v in by_fail.items()) or "none"))
    print("per request: " + ", ".join(f"{k} {'n/a' if v is None else v}" for k, v in cost.items())
          + f"; model failures {failures}" + (" (NOT a valid score: the model was not always reached)" if failures else ""))
    invalid = failures and not args.allow_model_failures  # a run where the model was not always reached is not a score
    return 1 if summary["wrong_product"] or summary["pass_rate"] < args.min_pass or invalid else 0


if __name__ == "__main__":
    sys.exit(main())
