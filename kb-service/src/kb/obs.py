"""Observability: one JSON log line per request on stdout, and in-process counters (Prometheus text format).

The log line and the counters hold ids, names already in the audit log (the agent name, a 16-character hash of the person),
stage names and numbers. Never question text, titles, bodies, URLs or tokens: the storage rule covers logs too.
Counters live in this process and reset when it restarts (the app runs one process).
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time

from kb import trace

ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")  # a caller's X-Request-Id is logged (client_request_id) only when it is a short plain token
COUNTS = ("model_calls", "model_failures", "live_calls", "live_failures", "pages_read")  # trace.count names that feed the counters
BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)  # seconds, request latency
META = ("agent", "user_hash", "caller", "sources", "reason")  # what a handler may add to its log line (obs.note)
_lock = threading.Lock()
_m: dict = {}


def reset() -> None:
    with _lock:
        _m.clear()
        _m.update(requests={}, counts=dict.fromkeys(COUNTS, 0), buckets=[0] * (len(BUCKETS) + 1), sum=0.0, since=time.time())


reset()


def begin(header: str | None) -> dict:
    """Always our own id (unique: two callers can never share one); a caller's X-Request-Id, when it is a short plain token,
    is kept beside it as client_request_id so the caller can find its request."""
    t = trace.start()
    if header and ID.fullmatch(header):
        t["client_id"] = header
    return t


def note(**kw) -> None:
    """Add log fields (META keys, or outcome) to this request's trace. A no-op outside a request."""
    if (t := trace.current()) is not None:
        t.setdefault("meta", {}).update(kw)


def summary(t: dict | None = None) -> dict:
    """The trace as returned with an answer: total ms so far, stages and counts. Numbers and stage names only."""
    t = t or trace.current() or trace.start()
    return {"ms": round((time.monotonic() - t["t0"]) * 1000), "stages": list(t["stages"]), "counts": dict(t["counts"])}


def outcome_of(ctx, label: str | None = None, final: str | None = None, clarify: bool = False, no_answer: bool = False) -> str:
    """answered | question_back | not_found | refused | no_answer. label: the console's outcome; final: the guarded answer's
    status; no_answer: evidence was found but no answer could be written (no model connected, or the model call failed)."""
    if clarify or label == "needs_clarification":
        return "question_back"
    if no_answer:
        return "no_answer"
    if final in ("answered", "partial") or label in ("existing_work_found", "located"):
        return "answered"
    if label == "nothing_found":
        return "not_found"
    if ctx.status != "ok":
        return "refused" if ctx.withheld and not ctx.thin_evidence else "not_found"  # a scan verdict, or nothing that holds it
    return "not_found" if final == "refused" or not ctx.sources else "answered"


REASONS = (("the request names", "unknown_name"), ("no page read is about", "off_subject"), ("evidence gate", "evidence_gate"),
           ("the security scans withheld", "scans_withheld"), ("the request asks about", "setting_absent"),
           ("the evidence comes from more than one product", "mixed_products"), ("no fetched page title", "no_title_match"),
           ("no cleared", "no_content"), ("model: sources do not", "model_no_answer"), ("the sources did not cover", "off_subject"),
           ("no claim survived", "no_claim_verified"), ("retry bar", "retry_bar"))


def reason_code(reason: str | None) -> str | None:
    """A refusal sentence -> a fixed code for the audit log and the log line. The sentence can quote the person's words or
    a subject they typed ("the request names WhatsApp"): it is shown to the person only, never written down."""
    return None if not reason else next((code for lead, code in REASONS if reason.startswith(lead)), "other")


def finish(t: dict, route: str, status: int) -> dict:
    """Write the request's log line and count it."""
    meta = t.get("meta", {})
    out = meta.get("outcome") or ("refused" if status in (401, 403, 429) else "error" if status >= 400 else "answered")
    s = summary(t)
    line = {"event": "kb_request", "request_id": t["id"], **({"client_request_id": t["client_id"]} if t.get("client_id") else {}),
            "route": route, "status": status, "outcome": out,
            **{k: meta[k] for k in META if k in meta}, **s}
    sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    sec = s["ms"] / 1000
    with _lock:
        key = (route, out)
        _m["requests"][key] = _m["requests"].get(key, 0) + 1
        for k in COUNTS:
            _m["counts"][k] += int(s["counts"].get(k, 0))
        _m["buckets"][next((i for i, b in enumerate(BUCKETS) if sec <= b), len(BUCKETS))] += 1
        _m["sum"] += sec
    return line


def _quantile(buckets: list[int], q: float) -> int | None:
    """The upper bound (ms) of the bucket holding the q-th request; None: no requests, or above the last bucket."""
    n, run = sum(buckets), 0
    for i, c in enumerate(buckets[:-1]):
        run += c
        if n and run >= q * n:
            return int(BUCKETS[i] * 1000)
    return None


def snapshot() -> dict:
    """Key numbers for /api/health (unauthenticated: counts only)."""
    with _lock:
        by: dict[str, int] = {}
        for (_, o), n in _m["requests"].items():
            by[o] = by.get(o, 0) + n
        return {"total": sum(by.values()), "by_outcome": by, "model_failures": _m["counts"]["model_failures"],
                "p50_ms": _quantile(_m["buckets"], 0.5), "p95_ms": _quantile(_m["buckets"], 0.95),
                "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_m["since"])), "per_process": True}


def prometheus() -> str:
    with _lock:
        out = ["# HELP kb_requests_total Requests by route and outcome (this process, since start).", "# TYPE kb_requests_total counter"]
        out += [f'kb_requests_total{{route="{r}",outcome="{o}"}} {n}' for (r, o), n in sorted(_m["requests"].items())]
        for k in COUNTS:
            out += [f"# TYPE kb_{k}_total counter", f"kb_{k}_total {_m['counts'][k]}"]
        out += ["# HELP kb_request_seconds Request latency.", "# TYPE kb_request_seconds histogram"]
        run = 0
        for b, c in zip((*BUCKETS, "+Inf"), _m["buckets"]):
            run += c
            out.append(f'kb_request_seconds_bucket{{le="{b}"}} {run}')
        out += [f"kb_request_seconds_sum {_m['sum']:.3f}", f"kb_request_seconds_count {run}",
                "# TYPE kb_process_start_time_seconds gauge", f"kb_process_start_time_seconds {_m['since']:.0f}"]
    return "\n".join(out) + "\n"


class Traced:
    """The audit logger, with the current request's id added to every entry it writes ("request")."""

    def __init__(self, inner):
        self._inner = inner

    def append(self, entry: dict, *a, **kw):
        t = trace.current()
        return self._inner.append({**entry, "request": t["id"]} if t and "request" not in entry else entry, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._inner, name)
