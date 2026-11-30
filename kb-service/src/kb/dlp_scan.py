"""M2 sensitive-data/DLP scanning — pattern matching for known credential
shapes across more providers than before, plus entropy-based detection for
generic secrets that don't match any named pattern (a random API key with
no recognizable prefix looks like nothing on this list but is still high
entropy — that's what the entropy pass catches that pure regex can't).
"""
from __future__ import annotations

import math
import re
from collections import Counter

from kb.security_models import ScanFinding, Severity

_NAMED_PATTERNS: dict[str, tuple[re.Pattern, Severity]] = {
    "aws_access_key": (re.compile(r"AKIA[0-9A-Z]{16}"), Severity.CRITICAL),
    "aws_secret_key": (re.compile(r"(?i)aws_secret_access_key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}"), Severity.CRITICAL),
    "gcp_api_key": (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), Severity.CRITICAL),
    "gcp_service_account_key": (re.compile(r'"type"\s*:\s*"service_account"'), Severity.CRITICAL),
    "azure_storage_connection_string": (re.compile(r"AccountKey=[A-Za-z0-9+/=]{20,}"), Severity.CRITICAL),
    "github_token": (re.compile(r"gh[pousr]_[A-Za-z0-9]{36}"), Severity.CRITICAL),
    "slack_token": (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), Severity.CRITICAL),
    "jwt": (re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), Severity.MEDIUM),
    "bearer_token": (re.compile(r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._~+/=-]{16,}"), Severity.MEDIUM),
    "private_key_block": (re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA |)?PRIVATE KEY-----"), Severity.CRITICAL),
    "ssn": (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), Severity.MEDIUM),
}

_CREDIT_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_ENTROPY_CANDIDATE = re.compile(r"\b[A-Za-z0-9+/_-]{24,}\b")
_ENTROPY_THRESHOLD_BITS_PER_CHAR = 4.0  # random base62-ish strings land ~5.0-5.9; prose/code rarely clears 4.0


def _luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _shannon_entropy_bits_per_char(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    length = len(s)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _check_credit_cards(text: str) -> list[ScanFinding]:
    findings = []
    for match in _CREDIT_CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"[ -]", "", match.group())
        # Card numbers start 2-6 (Mastercard 2/5, Amex 3, Visa 4, Discover 6); a 13-digit
        # Unix-millisecond timestamp ("1426238318243") starts with 1 and can pass Luhn.
        if 13 <= len(digits) <= 19 and digits[0] in "23456" and _luhn_valid(digits):
            findings.append(ScanFinding(check="sensitive_data", severity=Severity.CRITICAL, detail="credit_card pattern matched (Luhn-valid)"))
            break  # one finding per check is enough signal; avoid one hit per digit-run
    return findings


_SLUG_SEPARATORS = re.compile(r"[-_/.]+")
_MAX_SLUG_PART = 12


def _looks_like_slug(candidate: str) -> bool:
    """Readable URL paths / kebab identifiers (`load-testing-aws-k6-guide`,
    `r/SaaS/comments/1rp6jfy/most_saas_load_tests`) clear the entropy bar
    because they use many distinct letters, not because they're random —
    they were quarantining most real Confluence pages via citation links.
    A slug is >=3 separator-split parts, >=75% of them plain lowercase words
    or plain numbers. Random secrets (mixed case + digits inside every part)
    never look like that, so they still get flagged — including ones that sit
    inside a URL path or query string."""
    parts = [p for p in _SLUG_SEPARATORS.split(candidate) if p]
    if len(parts) < 3:
        return False
    wordlike = sum(1 for p in parts if (p.isalpha() and p.islower()) or p.isdigit()) / len(parts)
    # Also a slug: path made of short pieces with a few IDs/names mixed in
    # (`r/LocalLLaMA/comments/1e0s5bf`). A real secret always carries one long
    # random run (Slack webhook 24, AWS secret 40), so the longest-part cap
    # keeps those flagged.
    return wordlike >= 0.75 or (wordlike >= 0.5 and max(len(p) for p in parts) <= _MAX_SLUG_PART)


_IDENT_PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_MASK = "[REDACTED]"


def _looks_like_identifier(candidate: str) -> bool:
    """CamelCase names and mixed-case paths (`ContainerRegistryDBReplicaPoolDegraded`,
    `App-vNext/Polly/wiki/Polly-and-HttpClientFactory`) are readable words glued
    together; they quarantined a third of a public engineering corpus in the
    external lab review. Split at case changes and separators: readable text gives
    word-sized parts, a random secret breaks into one- and two-character scraps."""
    parts = _IDENT_PART.findall(candidate)
    if len(parts) < 2 or max(len(p) for p in parts) > 20:
        return False
    return sum(len(p) for p in parts) / len(parts) >= 3.5 and sum(len(p) <= 2 for p in parts) / len(parts) <= 0.25


def _is_suspect(candidate: str) -> bool:
    return (not _looks_like_slug(candidate) and not _looks_like_identifier(candidate)
            and _shannon_entropy_bits_per_char(candidate) >= _ENTROPY_THRESHOLD_BITS_PER_CHAR)


def _check_high_entropy_strings(text: str) -> list[ScanFinding]:
    for match in _ENTROPY_CANDIDATE.finditer(text):
        if _is_suspect(match.group()):
            return [
                ScanFinding(
                    check="sensitive_data", severity=Severity.MEDIUM,
                    detail=f"high-entropy string detected (unrecognized secret shape, {len(match.group())} chars)",
                )
            ]
    return []


def redact(text: str) -> str:
    """Mask what the MEDIUM checks flag (sample tokens, possible secrets) so the
    rest of a page stays usable. CRITICAL shapes are never masked: those reject."""
    for pattern, severity in _NAMED_PATTERNS.values():
        if severity == Severity.MEDIUM:
            text = pattern.sub(_MASK, text)
    return _ENTROPY_CANDIDATE.sub(lambda m: _MASK if _is_suspect(m.group()) else m.group(), text)


def scan(text: str) -> list[ScanFinding]:
    if not text:
        return []
    findings = []
    for label, (pattern, severity) in _NAMED_PATTERNS.items():
        if pattern.search(text):
            findings.append(ScanFinding(check="sensitive_data", severity=severity, detail=f"{label} pattern matched"))
    findings.extend(_check_credit_cards(text))
    if not findings:  # entropy scan is a catch-all; skip it once a named pattern already fired
        findings.extend(_check_high_entropy_strings(text))
    return findings
