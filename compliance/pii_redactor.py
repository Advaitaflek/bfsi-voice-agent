from __future__ import annotations

import re
from pydantic import BaseModel

_PAN_PATTERN = re.compile(r"\b[A-Za-z]{5}[0-9]{4}[A-Za-z]\b")
_AADHAAR_PATTERN = re.compile(r"(?<!\+)\b[2-9][0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4}\b")
_PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+91[\s\-]?)?[6-9]\d{9}(?!\d)")
_ACCOUNT_PATTERN = re.compile(r"(?<!\d)\d{9,18}(?!\d)")

_REDACTION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("PAN", _PAN_PATTERN, "[PAN_REDACTED]"),
    ("AADHAAR", _AADHAAR_PATTERN, "[AADHAAR_REDACTED]"),
    ("PHONE", _PHONE_PATTERN, "[PHONE_REDACTED]"),
    ("ACCOUNT", _ACCOUNT_PATTERN, "[ACCOUNT_REDACTED]"),
)


class RedactionResult(BaseModel):
    """Structured result of deterministic PII redaction."""

    redacted_text: str
    detected_types: list[str]


def redact_pii(text: str) -> RedactionResult:
    """Apply deterministic regex masking in strict specificity order.

    Order:
    1. PAN -> [PAN_REDACTED]
    2. Aadhaar -> [AADHAAR_REDACTED]
    3. Indian Mobile -> [PHONE_REDACTED]
    4. Bank Account (9-18 digits) -> [ACCOUNT_REDACTED]
    """
    if not text:
        return RedactionResult(redacted_text=text, detected_types=[])

    current = text
    detected: list[str] = []

    for pii_type, pattern, placeholder in _REDACTION_RULES:
        updated, count = pattern.subn(placeholder, current)
        if count > 0:
            detected.append(pii_type)
            current = updated

    return RedactionResult(redacted_text=current, detected_types=detected)
