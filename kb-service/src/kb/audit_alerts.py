"""Alert check over the audit chain: python -m kb.audit_alerts --data <dir> [--window-min 60] [--max-reads-per-agent N]
[--max-users-per-agent M] [--max-denials K]. Prints JSON, exits 1 when any agent is over a threshold (or a log's chain
is broken), 0 otherwise, so a scheduled job turns it into an alert. Read-only; prints counts only: never a user
identity (the log keeps a hash, and even that is only counted), never a question.

Covers the local chain files <data>/audit-YYYYMMDD.jsonl; a Lakebase-backed chain is not read here.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.audit_log import ChainIntegrityError, HashChainLogger

DENY_EVENTS = {"kb_service_call", "kb_service_rate_limit", "kb_service_context", "kb_layer_read", "zerotrust_access"}


def _agent(ev: dict) -> str:
    if ev.get("agent"):
        return ev["agent"]
    return ev.get("spiffe_id", "").rstrip("/").rsplit("/", 1)[-1]  # zerotrust_access names the agent only in its identity


def scan(data: Path, window_min: int, now: datetime | None = None) -> tuple[dict, list[str]]:
    since = (now or datetime.now(timezone.utc)) - timedelta(minutes=window_min)
    agents: dict[str, dict] = defaultdict(lambda: {"reads": 0, "users": set(), "denials": 0, "rate_limited": 0})
    unattributed, broken = 0, []
    for path in sorted(data.glob("audit-*.jsonl")):
        try:
            HashChainLogger(path).verify()
        except (ChainIntegrityError, ValueError, KeyError):
            broken.append(path.name)
        for line in path.read_text().splitlines():
            try:
                rec = json.loads(line)
                ev = rec["event"]
                if datetime.fromisoformat(rec["timestamp"]) < since:
                    continue
            except (ValueError, KeyError, TypeError):
                continue  # a damaged line is reported through the chain check above
            kind, who = ev.get("event"), _agent(ev)
            if kind == "kb_layer_read" and ev.get("decision") == "allow":
                a = agents[who]
                a["reads"] += 1
                a["users"].add(ev.get("user_hash"))
            elif kind in DENY_EVENTS and ev.get("decision") == "deny":
                if not who:
                    unattributed += 1  # unknown caller or a bad signature: no agent to blame
                    continue
                agents[who]["denials"] += 1
                agents[who]["rate_limited"] += kind == "kb_service_rate_limit"
    out = {n: {"reads": a["reads"], "distinct_users": len(a["users"]), "denials": a["denials"], "rate_limited": a["rate_limited"]}
           for n, a in sorted(agents.items())}
    return {"agents": out, "unattributed_denials": unattributed}, broken


def main(argv=None, now: datetime | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb.audit_alerts")
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--window-min", type=int, default=60)
    p.add_argument("--max-reads-per-agent", type=int, default=500)
    p.add_argument("--max-users-per-agent", type=int, default=50)
    p.add_argument("--max-denials", type=int, default=20)
    args = p.parse_args(argv)
    result, broken = scan(args.data, args.window_min, now)
    over = {}
    for n, a in result["agents"].items():
        why = [k for k, bad in (("reads", a["reads"] > args.max_reads_per_agent),
                                 ("distinct_users", a["distinct_users"] > args.max_users_per_agent),
                                 ("denials", a["denials"] > args.max_denials)) if bad]
        if why:
            over[n] = {**a, "over": why}
    if result["unattributed_denials"] > args.max_denials:
        over["(unattributed)"] = {"denials": result["unattributed_denials"], "over": ["denials"]}
    print(json.dumps({"window_min": args.window_min, "over": over, "broken_chains": broken, **result}, indent=2))
    return 1 if over or broken else 0


if __name__ == "__main__":
    sys.exit(main())
