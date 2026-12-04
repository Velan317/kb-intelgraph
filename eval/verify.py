"""Verification suite for the KB RAG + intelgraph solution. One command, PASS/FAIL per check.

    python3 verify.py                 unit tests + retrieval + latency + memory + fallback + pre-embedding
    python3 verify.py --with-llm      + end to end through the local LLM and the answer guard (starts Ollama, ~5 GB)
    python3 verify.py --with-trace    + ticket/PR/code/page traceability on the Apache Kafka graph (trace/kafka.db)
    python3 verify.py --quick         skip intelgraph's unit tests (~2 min)

Minimums are the measured results of 2026-11-25/26, so any check failing = a regression. The 48-question
set was used for tuning: these numbers are a regression gate, not an unbiased accuracy estimate.
Every run is memory-capped (guard.sh) and low priority. Report: verify-report.json.
"""
import json, os, re, statistics, subprocess, sys, time
from pathlib import Path

E = Path(__file__).resolve().parent
KB = Path.home() / "Projects/kb-intelgraph/kb-service"
IG = Path.home() / "Projects/intelgraph"
PY_KB, PY_IG = str(KB / ".venv/bin/python"), str(IG / ".venv/bin/python")
ENV = {**os.environ, "GUARD_NOT_BACKGROUND": "1", "KB_VECTOR_DB": str(E / "combo/vectors.db"), "KB_MODEL_THREADS": "3"}
MIN = {  # (set, route): (answers, traps refused)
    ("heldout", "full"): (35, 3), ("heldout", "kb"): (25, 6), ("lab", "full"): (31, 1), ("lab", "kb"): (32, 1)}
results = []


def check(name, ok, detail):
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name:34} {detail}", flush=True)


def guarded(log, cmd, limit=3072, env=None, cwd=E):
    t = time.time()
    p = subprocess.run([str(E / "guard.sh"), str(limit), str(log), *cmd], cwd=cwd, env=env or ENV)
    killed = "KILLED" in Path(log).read_text(errors="ignore")
    peak = max((float(x.split()[1]) for x in Path(f"{log}.mem").read_text().split("\n") if x.strip() and x.split()[1] != "?"), default=0) \
        if Path(f"{log}.mem").exists() else 0
    return p.returncode, Path(log).read_text(errors="ignore"), peak, killed, time.time() - t


def pytest(name, py, repo):
    log = E / f"verify/{name}.txt"
    code, out, peak, killed, _ = guarded(log, [py, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"], cwd=repo)
    m = re.search(r"(\d+) passed(?:, (\d+) failed)?", out)
    passed, failed = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, -1)
    check(f"unit tests: {name}", failed == 0 and passed > 0 and not killed, f"{passed} passed, {failed} failed, peak {peak:.0f} MB")


def replay(which, mode, extra_env=None):
    log = E / f"verify/replay-{which}-{mode}{'-graphdown' if extra_env else ''}.txt"
    for f in (log, Path(f"{log}.mem")):
        f.unlink(missing_ok=True)
    code, out, peak, killed, secs = guarded(log, [PY_KB, "combo/replay2.py", which, mode], env={**ENV, **(extra_env or {})})
    rows = json.loads((E / f"combo/v2-result-{which}-{mode}.json").read_text())
    kind = lambda r: r.get("kind", "deny")
    ans = sum(r["ok"] for r in rows if kind(r) in ("answer", "coverage"))
    traps = sum(r["ok"] for r in rows if kind(r) == "refuse")
    emb = re.search(r"question_time_embeddings=(\d+)", out)
    return {"code": code, "killed": killed, "peak": peak, "answers": ans, "traps": traps, "n": len(rows),
            "median_s": statistics.median(r["secs"] for r in rows if "secs" in r), "embedded": int(emb.group(1)) if emb else -1,
            "fails": [r["id"] for r in rows if not r["ok"]]}


def main():
    (E / "verify").mkdir(exist_ok=True)
    args = set(sys.argv[1:])
    if subprocess.run(["pgrep", "-x", "clamd"], capture_output=True).returncode != 0:
        print("starting clamd (every page is quarantined without it)")
        subprocess.run(["clamd", "--config-file=/opt/homebrew/etc/clamav/clamd.conf"], capture_output=True)
    check("virus scanner (clamd) running", subprocess.run(["pgrep", "-x", "clamd"], capture_output=True).returncode == 0, "")

    pytest("KB layer", PY_KB, KB)
    if "--quick" not in args:
        pytest("intelgraph", PY_IG, IG)

    runs = {}
    for (which, mode), (min_ans, min_traps) in MIN.items():
        r = runs[(which, mode)] = replay(which, mode)
        check(f"retrieval {which}/{'graph' if mode == 'full' else 'search-only'}",
              r["code"] == 0 and not r["killed"] and r["answers"] >= min_ans and r["traps"] >= min_traps,
              f"answers {r['answers']} (min {min_ans}), traps refused {r['traps']} (min {min_traps}), fails {r['fails']}")
    g = runs[("heldout", "full")]
    check("latency (pre-embedded pages)", g["median_s"] <= 2.0, f"median {g['median_s']:.2f} s/question (max 2.0)")
    check("memory per run", max(r["peak"] for r in runs.values()) <= 3072,
          f"peak {max(r['peak'] for r in runs.values()):.0f} MB (max 3072)")
    check("pre-embedding used", g["embedded"] >= 0 and g["embedded"] <= 50,
          f"{g['embedded']} passages embedded at question time on the held-out graph run (max 50)")
    down = replay("heldout", "full", {"GRAPH_DOWN": "1"})
    kb = runs[("heldout", "kb")]
    check("graph down -> search-only fallback", down["code"] == 0 and down["answers"] == kb["answers"] and down["traps"] == kb["traps"],
          f"graph down: {down['answers']} answers / {down['traps']} traps; search-only: {kb['answers']} / {kb['traps']}")
    check("audit hash chains intact", all(r["code"] == 0 for r in [*runs.values(), down]), "every replay ends with audit.verify()")

    if "--with-llm" in args:
        started = subprocess.run(["pgrep", "-f", "ollama serve"], capture_output=True).returncode != 0
        if started:
            subprocess.Popen(["nice", "-n", "10", "ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env={**os.environ, "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"})
            time.sleep(5)
        log = E / "verify/e2e.txt"
        code, out, peak, killed, _ = guarded(log, [PY_KB, "combo/e2e.py", "full"])
        m = re.search(r"answers (\d+)/40\s+traps refused (\d+)/8\s+tokens/question (\d+)", out)
        a, t, tok = (int(x) for x in m.groups()) if m else (0, 0, 0)
        check("end to end (LLM + answer guard)", code == 0 and a >= 31 and t == 8,
              f"answers {a}/40 (min 31), traps refused {t}/8 (min 8), {tok} tokens/question")
        check("LLM tokens per question", 0 < tok <= 1500, f"{tok} (max 1500)")
        if started:
            subprocess.run(["pkill", "-f", "ollama"])

    if "--with-trace" in args:
        log = E / "verify/trace.txt"
        code, out, peak, killed, _ = guarded(log, [PY_IG, "trace/eval_trace.py"], limit=4096)
        res = json.loads((E / "trace/trace_result.json").read_text()) if code == 0 else {}
        for name, (min_p, min_r) in TRACE_MIN.items():
            v = res.get(name, {})
            p, r = v.get("precision", 0) or 0, v.get("recall", 0) or 0
            check(f"trace {name}", code == 0 and p >= min_p and r >= min_r, f"precision {p:.1%} (min {min_p:.0%}), recall {r:.1%} (min {min_r:.0%})")

    bad = [r for r in results if not r["ok"]]
    (E / "verify-report.json").write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "checks": results}, indent=1))
    print(f"\n{len(results) - len(bad)}/{len(results)} checks passed" + (f"; FAILED: {[r['check'] for r in bad]}" if bad else ""))
    sys.exit(1 if bad else 0)


TRACE_MIN = {  # (min precision, min recall), measured 2026-11-26 on Apache Kafka; key = merge commits since 2025-06
    "T1 ticket<->PR": (0.90, 0.99),      # 92.6% precision: PR bodies also cite related tickets ("follow-up to")
    "T2 PR->files": (0.99, 0.99), "T3 page->ticket": (0.98, 0.98), "T4 ticket->parent": (0.99, 0.99),
    "T5 page->code": (0.99, 0.98), "T6 code->page": (0.99, 0.98)}

if __name__ == "__main__":
    main()
