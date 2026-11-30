"""Documentation from code, on demand: for when the pages are a mess and the code is clear.

    python -m kb.docs_from_code document orbit/escalation.py --title "Escalation"   -> a page draft
    python -m kb.docs_from_code audit orbit/escalation.py --page messy.md          -> what the page gets wrong

Never runs by itself and never publishes: it prints a draft for a person to review. The code is the
only source. Every line of the draft goes through the same answer guard the agents use
(kb.grounding): it must cite a file, every number and name in it must appear verbatim in that file,
and a judge must confirm the file states it. Lines that fail are dropped and listed, never kept.
That is why values read as the code writes them ("240 seconds", not "4 minutes").

`audit` lists statements in an existing page that the code contradicts. A finding is kept only if
the code line it quotes really is in the code, so the model cannot invent the evidence.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from kb import generation, grounding

MAX_CODE_CHARS = 24_000  # per run; ponytail: whole files in one prompt, split per file if a module outgrows this
DOCUMENT_PROMPT = """You write reference documentation from source code. The SOURCES are code files.
Rules:
- Markdown: a few `## ` headings, under each a list of `- ` bullets, one fact per bullet, one sentence each.
- Every bullet ends with the citation of the file that states it, e.g. [S1].
- Only what the code states. No advice, no guesses, no history, nothing about what is "likely".
- Write names and values exactly as the code writes them (240 seconds, not 4 minutes; `voice`, not "phone call").
- Cover: what the module does, the rules it applies, each setting and its value, edge cases the code handles."""
REPAIR_PROMPT = """A documentation line failed a check against the code in SOURCES. Rewrite it as ONE sentence that states only
what the code states, using the code's own names and values, ending with its citation like [S1]. If the code does
not state it, reply DROP."""
AUDIT_PROMPT = """You check numbered STATEMENTS taken from a documentation page against the CODE they describe.
Judge every statement in turn, however informal or hedged ("i think", "we said", "decided"). Report each one the code
contradicts: a different value, order, limit, condition or outcome. Convert units before comparing (a setting of
240 seconds contradicts a page that says 5 minutes). A statement that adds an exception, a condition or a second value
("only for premium customers", "one region still uses the old value") is contradicted when the code applies one rule
or one value to everyone: quote that rule. Skip statements about things the code does not deal with.
Reply with JSON only, a list (empty if none):
[{"page_says": "<the statement, copied exactly>", "code_says": "<plain statement of what the code does>",
  "code_quote": "<one line copied exactly from the code that proves it>"}]"""
AUDIT_BATCH = 6  # statements per call: one call over a whole noisy page skipped whole sections (a meeting-notes page: 0 found)


def _sources(files: list[Path]) -> dict[str, tuple[str, str]]:
    out = {f"S{i}": (str(f), f.read_text()) for i, f in enumerate(files, 1)}
    if sum(len(t) for _, t in out.values()) > MAX_CODE_CHARS:
        raise ValueError(f"more than {MAX_CODE_CHARS} characters of code: document fewer files per run")
    return out


def document(files: list[Path], title: str) -> dict:
    """A verified page draft. {"markdown", "kept", "removed": [{"line", "why"}]}"""
    src = _sources(files)
    draft = generation.chat(DOCUMENT_PROMPT, "SOURCES:\n\n" + generation.format_sources(
        [(label, name, text) for label, (name, text) in src.items()]) + f"\n\nWrite the page: {title}", max_tokens=1200)
    texts = {label: text for label, (_, text) in src.items()}
    lines, removed, kept = [f"# {title}", "", "_Generated from code on request. Source: " + ", ".join(
        f"`{name}` [{label}]" for label, (name, _) in src.items()) + ". Every line below was checked against it._"], [], 0
    def check(line: str) -> tuple[str, str]:  # (verified text, "") or ("", why it failed)
        checks = grounding.verify(line, texts)
        bad = [c for c in checks if not c.supported]
        if not checks or bad:
            return "", "; ".join(r for c in bad for r in c.reasons) or "not a statement"
        return " ".join(c.text for c in checks), ""

    for line in draft.splitlines():
        if not line.strip() or line.lstrip().startswith("# "):
            continue
        if line.lstrip().startswith("#"):
            lines += ["", line.strip()]
            continue
        good, why = check(line)
        if not good:  # one repair: a true fact is often lost to loose wording. The rewrite faces the same checks.
            fixed = generation.chat(REPAIR_PROMPT, "SOURCES:\n\n" + generation.format_sources(
                [(label, name, text) for label, (name, text) in src.items()]) + f"\n\nLINE: {line.strip()}\nFAILED BECAUSE: {why}", max_tokens=120)
            good = "" if fixed.strip().upper().startswith("DROP") else check(fixed.strip().splitlines()[0])[0]
        if not good:
            removed.append({"line": line.strip(), "why": why})
            continue
        lines.append("- " + good.lstrip("-* "))
        kept += 1
    # A heading whose bullets were all removed says nothing: drop it.
    body = [ln for i, ln in enumerate(lines) if not (ln.startswith("##") and (i + 1 == len(lines) or not lines[i + 1].startswith("- ")))]
    return {"markdown": re.sub(r"\n{3,}", "\n\n", "\n".join(body)).strip() + "\n", "kept": kept, "removed": removed}


def audit(page_text: str, files: list[Path]) -> list[dict]:
    """Statements in the page that the code contradicts, each with the code line that proves it."""
    src = _sources(files)
    code = "\n\n".join(f"# file: {name}\n{text}" for name, text in src.values())
    squash = lambda s: re.sub(r"\s+", " ", s).strip()
    page = re.sub(r"\\([^\w\s])", r"\1", page_text)  # Markdown export escapes ("-\>", "1\."): the model quotes the plain form
    # A question on the page asserts nothing, so it cannot be contradicted: never sent, never reported.
    statements = [s for s in grounding.split_claims(page) if not s.rstrip().endswith("?")]
    code_flat, page_flat, out = squash(code), squash(page).lower(), []
    for i in range(0, len(statements), AUDIT_BATCH):
        numbered = "\n".join(f"{n}. {s}" for n, s in enumerate(statements[i:i + AUDIT_BATCH], 1))
        reply = generation.chat(AUDIT_PROMPT, f"CODE:\n{code}\n\nSTATEMENTS:\n{numbered}", max_tokens=1500)
        found = re.search(r"\[.*\]", reply, re.S)
        try:
            findings = json.loads(found.group(0)) if found else []
        except ValueError:  # not JSON: nothing from this batch can be verified, so nothing is kept
            findings = []
        out += [f for f in findings  # evidence must be real on both sides, or the finding is dropped
                if isinstance(f, dict) and squash(str(f.get("code_quote", ""))) and squash(str(f["code_quote"])) in code_flat
                and squash(str(f.get("page_says", ""))) and squash(str(f["page_says"])).lower() in page_flat
                and not squash(str(f["page_says"])).endswith("?")]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=["document", "audit"])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--title", default="")
    ap.add_argument("--page", type=Path, help="audit: the existing page, as text or Markdown")
    a = ap.parse_args(argv)
    if a.mode == "document":
        out = document(a.files, a.title or a.files[0].stem.replace("_", " ").title())
        print(out["markdown"])
        print(f"kept {out['kept']} lines, removed {len(out['removed'])}", file=sys.stderr)
        for r in out["removed"]:
            print(f"  removed: {r['line'][:110]}  ({r['why']})", file=sys.stderr)
    else:
        if not a.page:
            ap.error("audit needs --page")
        print(json.dumps(audit(a.page.read_text(), a.files), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
