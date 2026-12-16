from __future__ import annotations

import re

_PROHIBITED_GUARANTEE_PATTERN = re.compile(
    r"(?:"
    r"\bguaranteed\s+(?:returns?|\d+(?:\.\d+)?\s*%)"
    r"|\bfixed\s+returns?"
    r"|\bpakka\s+returns?"
    r"|\b100\s*%\s*safe(?:\s+returns?)?"
    r"|\bassured\s+returns?"
    r"|\bzero[\s\-]*risk\s+returns?"
    r")",
    re.IGNORECASE,
)


def evaluate_compliance(speaker: str, redacted_text: str, pii_types: list[str]) -> str:
    """Evaluate a redacted turn against SEBI return-guarantee rules and PII status.

    Returns one of:
    - 'VIOLATION_GUARANTEED_RETURN'
    - 'PII_MASKED'
    - 'COMPLIANT'
    """
    if speaker.upper() == "AGENT" and _PROHIBITED_GUARANTEE_PATTERN.search(redacted_text):
        return "VIOLATION_GUARANTEED_RETURN"
    if len(pii_types) > 0:
        return "PII_MASKED"
    return "COMPLIANT"
