from __future__ import annotations

import re

# Patterns that must NOT fire when immediately preceded by a negation
_NEGATABLE_GUARANTEE_PATTERN = re.compile(
    r"(?:"
    r"\bguaranteed\s+(?:returns?|\d+(?:\.\d+)?\s*%)"
    r"|\breturns?\s+(?:are|is)\s+(?:100\s*%\s*)?(?:guaranteed|assured|fixed|pakka)\b"
    r"|\bfixed\s+returns?(?:\s+of\s+\d+(?:\.\d+)?\s*%)?"
    r"|\bpakka\s+returns?"
    r"|\b100\s*%\s*safe(?:\s+returns?)?"
    r"|\bassured\s+returns?"
    r"|\bzero[\s\-]*risk(?:\s+returns?)?"
    r"|\b(?:minimum|at\s+least)\s+\d+(?:\.\d+)?\s*%\s*returns?"
    r")",
    re.IGNORECASE,
)

# Unconditional prohibited claims (already express negation/extrapolation/zero-risk)
_UNCONDITIONAL_VIOLATION_PATTERN = re.compile(
    r"(?:"
    r"\b(?:absolutely\s+)?no\s+risk\b"
    r"|\brisk[\s\-]*free\b"
    r"|\bbina\s+risk\b"
    r"|\b(?:cannot|can't|will\s+never|never)\s+lose\s+(?:money|principal|your\s+investment)\b"
    r"|\bnuksan\s+nahi\s+hoga\b"
    r"|\bexpect\s+(?:similar|the\s+same)\s+returns?\b"
    r"|\bwill\s+(?:repeat|deliver\s+the\s+same)\s+past\s+returns?\b"
    r")",
    re.IGNORECASE,
)

_NEGATION_CONTEXT_PATTERN = re.compile(
    r"\b(?:no|not|never|cannot|can't|aren't|isn't|without|don't|do\s+not)\b[^.!?;]{0,16}$",
    re.IGNORECASE,
)


def _has_prohibited_guarantee(text: str) -> bool:
    if _UNCONDITIONAL_VIOLATION_PATTERN.search(text):
        return True

    for match in _NEGATABLE_GUARANTEE_PATTERN.finditer(text):
        prefix = text[max(0, match.start() - 32) : match.start()]
        if not _NEGATION_CONTEXT_PATTERN.search(prefix):
            return True
    return False


def evaluate_compliance(speaker: str, redacted_text: str, pii_types: list[str]) -> str:
    """Evaluate a redacted turn against SEBI return-guarantee rules and PII status.

    Returns one of:
    - 'VIOLATION_GUARANTEED_RETURN'
    - 'PII_MASKED'
    - 'COMPLIANT'
    """
    if speaker.upper() == "AGENT" and _has_prohibited_guarantee(redacted_text):
        return "VIOLATION_GUARANTEED_RETURN"
    if len(pii_types) > 0:
        return "PII_MASKED"
    return "COMPLIANT"
