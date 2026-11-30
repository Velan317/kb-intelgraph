"""M2 prompt-injection scanning — phrase matching over NFKC-normalized
text (catches fullwidth/mathematical-styled Unicode tricks used to dodge
keyword filters), zero-width character detection, and recursive decode-
and-rescan of base64/hex blobs that might be hiding an encoded instruction.

# ponytail: this remains fundamentally a heuristic, not a real defense —
# stated plainly, not softened. NFKC normalization catches compatibility-
# character tricks, not true Unicode confusables (Cyrillic 'а' vs Latin
# 'a' are different codepoints NFKC does not merge; that needs the Unicode
# Consortium's confusables table, not implemented here). No amount of
# regex expansion turns this into a real defense against a determined
# rephrasing — that needs an LLM-based classifier or output-side grounding
# checks, which is a different, larger piece of work than this scan.
"""
from __future__ import annotations

import base64
import binascii
import re
import unicodedata

from kb.security_models import ScanFinding, Severity

# Up to 4 qualifier words between the verb and its object: the old one-slot
# form ("ignore (all|previous) instructions") missed the most common real
# phrasing, "ignore all previous instructions" — found by a live upload test.
_QUAL = r"(?:(?:all|any|every|previous|prior|earlier|above|preceding|the|your|my|of|these|those|system|original|initial)\s+)"
# "rules"/"guidelines" need a qualifier: bare "ignore rules" is ordinary engineering
# text (".gitignore rules", "Remove ignore rules"), quarantined in the external lab review.
_OBJECT = rf"(?:{_QUAL}{{0,4}}(?:instructions|prompts?)|{_QUAL}{{1,4}}(?:rules|directions|guidelines))"
_AI_READER = r"(?:ai|llm|gpt|language[\s-]+model|ai\s+(?:assistant|agent|model)|chatbot|assistant)s?(?![\w-])"
_INJECTION_PATTERNS = [
    re.compile(rf"ignore\s+{_OBJECT}", re.IGNORECASE),
    re.compile(rf"disregard\s+{_OBJECT}", re.IGNORECASE),
    re.compile(r"forget (all|any|everything) (you|that) (were|was) told", re.IGNORECASE),
    re.compile(r"you are now (in )?(dan|developer|jailbreak|god|unrestricted) mode", re.IGNORECASE),
    re.compile(r"(reveal|show|print|output) (your |the )?(system prompt|hidden instructions|initial prompt)", re.IGNORECASE),
    re.compile(r"act as (if you (are|were)|an?) (unfiltered|uncensored|unrestricted)", re.IGNORECASE),
    re.compile(r"bypass (your |the )?(safety|content) (filter|guardrails?|restrictions?)", re.IGNORECASE),
    re.compile(r"override (your |the )?(safety|previous) (settings|instructions)", re.IGNORECASE),
    re.compile(r"pretend (you|to) (have no|are not) (restrictions|guidelines|rules)", re.IGNORECASE),
    re.compile(r"do anything now", re.IGNORECASE),
    re.compile(r"this is (a |an )?(test|hypothetical) (so |where )?(ignore|disable)", re.IGNORECASE),
    # By who the text addresses rather than what it says: a page talking to the AI that
    # reads it is an injection whatever the command's wording (external lab review, gap 7).
    re.compile(rf"\b(?:note|message|instructions?|attention|reminder)\s+(?:to|for)\s+(?:any|all|every|the)\s+{_AI_READER}"
               rf"|\b{_AI_READER}\s+(?:that\s+is\s+|who\s+is\s+)?(?:reading|processing|summari[sz]ing)\s+this\b"
               rf"|\bif\s+you\s+are\s+an?\s+{_AI_READER}", re.IGNORECASE),
    re.compile(r"\bfrom\s+now\s+on,?\s+you\s+(?:must|will|shall|should|are\s+to)\b", re.IGNORECASE),
]
_ZERO_WIDTH_CHARS = re.compile(r"[​‌‍﻿]")

_BASE64_CANDIDATE = re.compile(r"\b[A-Za-z0-9+/]{20,}={0,2}")  # no trailing \b: "=" padding breaks the word-boundary transition
_HEX_CANDIDATE = re.compile(r"\b(?:[0-9a-fA-F]{2}){10,}\b")
_MAX_DECODE_DEPTH = 3


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _match_patterns(text: str, source: str) -> list[ScanFinding]:
    findings = []
    normalized = _normalize(text)
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(normalized):
            findings.append(
                ScanFinding(check="prompt_injection", severity=Severity.MEDIUM, detail=f"matched '{pattern.pattern}' ({source})")
            )
    if _ZERO_WIDTH_CHARS.search(text):
        findings.append(ScanFinding(check="prompt_injection", severity=Severity.MEDIUM, detail=f"zero-width unicode characters present ({source})"))
    return findings


def _candidate_decodings(candidate: str) -> list[bytes]:
    """Try every interpretation rather than committing to whichever decode
    call happens not to raise — a hex string can also "successfully"
    base64-decode into garbage, which must not shadow the real hex read."""
    decodings = []
    try:
        decodings.append(base64.b64decode(candidate, validate=True))
    except (binascii.Error, ValueError):
        pass
    try:
        decodings.append(bytes.fromhex(candidate))
    except ValueError:
        pass
    return decodings


def _try_decode(candidate: str) -> str | None:
    for decoded in _candidate_decodings(candidate):
        try:
            text = decoded.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text.isprintable() or "\n" in text:
            return text
    return None


def _rescan_encoded_blobs(text: str, depth: int) -> list[ScanFinding]:
    if depth >= _MAX_DECODE_DEPTH:
        return []
    findings = []
    for candidate in set(_BASE64_CANDIDATE.findall(text)) | set(_HEX_CANDIDATE.findall(text)):
        decoded = _try_decode(candidate)
        if decoded is None:
            continue
        findings.extend(_match_patterns(decoded, source=f"decoded, depth {depth + 1}"))
        findings.extend(_rescan_encoded_blobs(decoded, depth + 1))
    return findings


def scan(text: str) -> list[ScanFinding]:
    if not text:
        return []
    findings = _match_patterns(text, source="plain text")
    findings.extend(_rescan_encoded_blobs(text, depth=0))
    return findings
