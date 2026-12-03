"""Live end-to-end test of uploads + the new Confluence page, through the running
server's real HTTP endpoints (same calls the browser makes).

    cd demo/live_rag && ../../.venv/bin/python live_upload_test.py   # server must be running
Writes upload_test_report.json and prints a pass/fail line per check.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

BASE = "http://127.0.0.1:8765"
FILES = Path(__file__).parent / "eval_files"
client = httpx.Client(base_url=BASE, timeout=300)


# The antivirus test string is built in memory, never stored as a file (scanners quarantine it).
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-" + b"TEST-FILE!$H+H*"


def upload(session: str, name: str, identity: str = "requirement-agent") -> tuple[int, dict]:
    data = EICAR if name == "eicar_test.txt" else (FILES / name).read_bytes()
    r = client.post("/upload", content=data,
                    headers={"X-KB-Session": session, "X-KB-Identity": identity, "X-Filename": quote(name)})
    return r.status_code, r.json()


def ask(session: str | None, q: str) -> dict:
    out = client.post("/query", json={"requirement": q, "identity": "requirement-agent", "top_k": 5, "session_id": session}).json()
    m8 = out["stages"]["m8"]
    cited = sorted({f"{h['source']}:{h['title']}" + (f" p.{h['page']}" if h["page"] else "")
                    for i, h in enumerate(out["hits"], start=1) if f"[S{i}]" in m8["answer"]})
    return {"q": q, "status": m8["status"], "answer": m8["answer"], "reason": m8.get("refusal_reason"),
            "cited": cited, "removed": [c["text"] for c in m8["claims"] if not c["supported"]],
            "upload_chunks": out["stages"]["m4_m6"].get("upload_chunks", 0)}


def has(text: str, *groups: str) -> bool:
    return all(any(alt.lower() in text.lower() for alt in g.split("|")) for g in groups)


def main() -> None:
    s, other = str(uuid.uuid4()), str(uuid.uuid4())
    checks: list[tuple[str, bool, object]] = []

    # 1. Security: hostile files must be refused, each for the right reason
    expected = {"quarterly_report.docm": "macro", "eicar_test.txt": "antivirus", "scanned_contract.pdf": "OCR",
                "meeting_notes_injection.txt": "prompt injection"}
    for name, why in expected.items():
        code, body = upload(s, name)
        checks.append((f"refuse {name}", code == 422 and why in body.get("error", ""), body.get("error")))
    code, body = upload(s, "refund_sla_addendum.docx", identity="unregistered-service")
    checks.append(("refuse upload from identity not in policy", code == 403, body.get("error")))

    # 2. Good files accepted
    uploaded = {}
    for name in ("captain_incentive_FY27.pdf", "refund_sla_addendum.docx"):
        code, body = upload(s, name)
        uploaded[name] = body
        checks.append((f"accept {name}", code == 200 and body.get("chunks", 0) > 0, body))

    # 3. Answers: new Confluence page, PDF (with page numbers), DOCX, cross-source, trap
    qa = [
        ("Confluence page: schedule + paging", "What time does the nightly ledger reconciliation job start, and who gets paged after repeated mismatches?",
         lambda a: a["status"] != "refused" and has(a["answer"], "02:30", "finance-oncall") and any("Ledger Reconciliation" in c for c in a["cited"])),
        ("Confluence page: retention", "How long are ledger reconciliation reports retained?",
         lambda a: a["status"] != "refused" and has(a["answer"], "400 days")),
        ("PDF page 1: bonus rule", "How many rides must a captain complete in a week to earn the incentive bonus, and how much is the bonus?",
         lambda a: a["status"] != "refused" and has(a["answer"], "45", "1,200|1200") and any("p.1" in c for c in a["cited"])),
        ("PDF page 2: payout day", "On which day are captain incentive bonus payouts settled?",
         lambda a: a["status"] != "refused" and has(a["answer"], "Tuesday") and any("p.2" in c for c in a["cited"])),
        ("DOCX: refund SLA + escalation", "How long do refunds for disputed trips have to settle, and where do unresolved cases escalate?",
         lambda a: a["status"] != "refused" and has(a["answer"], "72", "payments-tier2")),
        ("Cross-source: PDF + DOCX", "When are captain incentive bonuses paid out, and how quickly must disputed trip refunds settle?",
         lambda a: a["status"] != "refused" and has(a["answer"], "Tuesday", "72")),
        ("Trap: 60 rides (file only states 45)", "What weekly bonus does a captain earn for completing 60 rides?",
         lambda a: a["status"] == "refused" or not has(a["answer"], "60 rides")),
    ]
    answers = []
    for label, q, ok in qa:
        a = ask(s, q)
        answers.append(a | {"label": label})
        checks.append((label, ok(a), a["answer"] or f"REFUSED: {a['reason']}"))

    # 4. Isolation: another session must not see this session's files
    a = ask(other, qa[2][1])
    checks.append(("other session cannot see the PDF", a["upload_chunks"] == 0 and not has(a["answer"], "1,200|1200"), a["answer"] or a["reason"]))

    # 5. Removal: delete the PDF, the fact must be gone
    client.request("DELETE", "/upload", headers={"X-KB-Session": s, "X-File-Id": uploaded["captain_incentive_FY27.pdf"]["file_id"]})
    a = ask(s, qa[2][1])
    checks.append(("removed PDF is no longer used", not has(a["answer"], "1,200|1200"), a["answer"] or a["reason"]))
    client.request("DELETE", "/upload", headers={"X-KB-Session": s})

    width = max(len(c[0]) for c in checks)
    for label, passed, detail in checks:
        print(f"{'PASS' if passed else 'FAIL'}  {label:<{width}}  {str(detail)[:150]}")
    print(f"\n{sum(c[1] for c in checks)}/{len(checks)} checks passed")
    (Path(__file__).parent / "upload_test_report.json").write_text(json.dumps(
        {"checks": [{"check": c[0], "passed": c[1], "detail": c[2]} for c in checks], "answers": answers}, indent=1, default=str))


if __name__ == "__main__":
    main()
