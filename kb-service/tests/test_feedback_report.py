"""The feedback report: counts, grouping of wrong answers, both audit file names, broken chains, no identities."""
import json
from datetime import datetime, timedelta, timezone

from kb import feedback_report
from kb.audit_log import HashChainLogger

CALLER = "0123456789abcdef"  # stands for the caller hash the console logs; it must never be printed


def ask(log, answer):
    log.append({"event": "kb_console_ask", "decision": "allow", "caller": CALLER, "chars": 30, "answer": answer})


def fb(log, answer, verdict, comment="", sources=()):
    log.append({"event": "kb_console_feedback", "decision": "allow", "caller": CALLER, "answer": answer,
                "verdict": verdict, "comment": comment, "sources": list(sources)})


def test_counts_groups_and_privacy(tmp_path, capsys):
    old = HashChainLogger(tmp_path / "audit-20261201.jsonl")  # old name form
    new = HashChainLogger(tmp_path / "audit-20261208-101500-ab12cd.jsonl")  # new name form
    for a in ("a1", "a2", "a3", "a4", "a5"):
        ask(new, a)
    fb(new, "a1", "correct", sources=["Delivery Retry Policy"])
    fb(new, "a2", "wrong", "about another product", ["Lumen Scan: Image and File Upload Design"])
    fb(new, "a3", "wrong", "not what I asked", ["Lumen Scan: Image and File Upload Design"])
    fb(new, "a4", "wrong", "no pages at all", [])
    ask(old, "old1")
    fb(old, "old1", "wrong", "other file", ["Quiet Hours"])
    now = datetime.now(timezone.utc) + timedelta(days=1)  # every entry was written moments ago: inside 7 days
    old_age = now + timedelta(days=30)  # from here they are all outside the window
    result, broken = feedback_report.scan(tmp_path, 7, now)
    assert not broken
    assert (result["answers_asked"], result["correct"], result["wrong"], result["no_feedback"]) == (6, 1, 4, 1)
    top = result["wrong_by_pages_shown"][0]
    assert top["sources"] == ["Lumen Scan: Image and File Upload Design"] and top["count"] == 2
    assert {x["comment"] for x in top["answers"]} == {"about another product", "not what I asked"}
    assert result["wrong_by_pages_shown"][1]["sources"] == ["(no pages shown)"]
    assert feedback_report.scan(tmp_path, 7, old_age)[0]["answers_asked"] == 0  # everything is outside the window
    assert feedback_report.main(["--data", str(tmp_path)]) == 0
    printed = capsys.readouterr().out
    assert CALLER not in printed and "caller" not in printed and "no question text" in printed
    assert json.loads(printed)["wrong"] == 4


def test_a_tampered_chain_is_reported_and_fails(tmp_path, capsys):
    log = HashChainLogger(tmp_path / "audit-20261208.jsonl")
    ask(log, "a1")
    fb(log, "a1", "wrong", "x", ["Quiet Hours"])
    lines = log.path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["event"]["verdict"] = "correct"
    lines[1] = json.dumps(rec)
    log.path.write_text("\n".join(lines) + "\n")
    assert feedback_report.main(["--data", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["broken_chains"] == ["audit-20261208.jsonl"]


def test_no_files_is_an_empty_report(tmp_path):
    result, broken = feedback_report.scan(tmp_path, 7)
    assert broken == [] and result["answers_asked"] == 0 and result["wrong_by_pages_shown"] == []
