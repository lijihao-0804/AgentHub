"""Shared redaction rules for safe trace and audit fields."""

import re

_VALUE_REDACTIONS = (
    (re.compile(r"(?a:\b)sk-[A-Za-z0-9_-]{12,}(?a:\b)"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?a:\b)Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (
        re.compile(r"(?a:\b)eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9._-]+\.[A-Za-z0-9._-]+(?a:\b)"),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(r"(?a:\b)[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?a:\b)"),
        "[REDACTED_EMAIL]",
    ),
    (re.compile(r"(?<!\d)\+?\d(?:[ -]*\d){9,}(?!\d)"), "[REDACTED_PHONE]"),
)


def redact_value(value: str) -> str:
    for pattern, replacement in _VALUE_REDACTIONS:
        value = pattern.sub(replacement, value)
    return value
