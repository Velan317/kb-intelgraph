"""What people said about the console's answers: python -m kb.feedback_report --data <dir> [--days 7]

Reads the audit chains <data>/audit-*.jsonl (both name forms: audit-YYYYMMDD.jsonl and audit-YYYYMMDD-<start id>.jsonl),
verifies each one, and prints JSON: how many answers were marked correct, wrong, or never marked, and the wrong ones grouped
by the pages they showed, so a reviewer can turn each group into an entry of eval/requests/requests.json. Exits 1 when a
chain is broken. Read-only.

What the log holds decides what this can say. It stores NO question text and no answer text, only: the answer id, the verdict,
the person's comment, and the titles of the pages shown. So the reviewer gets the comment and the sources, not the question.
To go further, the console would have to log the question (or a hash of it plus the request kind and answer status); that is a
privacy decision for the owner and is not done here. The caller hash in the log is never printed.

Covers local chain files; a Lakebase-backed chain is not read here (same limit as kb.audit_alerts).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.audit_log import ChainIntegrityError, HashChainLogger

NOTE = ("The log keeps no question text and no answer status: each wrong answer is described by its comment and the page titles shown. "
        "To list the question itself the console would have to log it, which is the owner's privacy decision.")


def scan(data: Path, days: int, now: datetime | None = None) -> tuple[dict, list[str]]:
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    asked: dict[str, datetime] = {}
    given: dict[str, dict] = {}  # answer id -> its feedback (a second one is refused by the console, so the first stands)
    broken = []
    for path in sorted(data.glob("audit-*.jsonl")):
        try:
            HashChainLogger(path).verify()
        except (ChainIntegrityError, ValueError, KeyError):
            broken.append(path.name)
        for line in path.read_text().splitlines():
            try:
                rec = json.loads(line)
                ev, when = rec["event"], datetime.fromisoformat(rec["timestamp"])
            except (ValueError, KeyError, TypeError):
                continue  # a damaged line is reported by the chain check
            if ev.get("event") == "kb_console_ask" and isinstance(ev.get("answer"), str):
                asked[ev["answer"]] = when
            elif ev.get("event") == "kb_console_feedback" and isinstance(ev.get("answer"), str) and ev["answer"] not in given:
                given[ev["answer"]] = {"when": when, "verdict": ev.get("verdict"), "comment": ev.get("comment", ""),
                                       "sources": ev.get("sources") if isinstance(ev.get("sources"), list) else []}
    recent = {a for a, t in asked.items() if t >= since}
    fb = {a: f for a, f in given.items() if f["when"] >= since}
    groups: dict[tuple, list[dict]] = {}
    for a, f in sorted(fb.items(), key=lambda kv: kv[1]["when"]):
        if f["verdict"] == "wrong":
            groups.setdefault(tuple(f["sources"]), []).append({"answer": a, "when": f["when"].isoformat(timespec="minutes"), "comment": f["comment"]})
    wrong = [{"sources": list(s) or ["(no pages shown)"], "count": len(v), "answers": v}
             for s, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    return {"days": days, "answers_asked": len(recent), "correct": sum(f["verdict"] == "correct" for f in fb.values()),
            "wrong": sum(f["verdict"] == "wrong" for f in fb.values()), "no_feedback": len(recent - set(given)),
            "wrong_by_pages_shown": wrong, "note": NOTE}, broken


def main(argv=None, now: datetime | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb.feedback_report")
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args(argv)
    result, broken = scan(args.data, args.days, now)
    print(json.dumps({**result, "broken_chains": broken}, indent=2))
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
