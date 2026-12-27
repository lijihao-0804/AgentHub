"""Shared redaction rules for safe trace and audit fields."""

import re

_VALUE_REDACTIONS = (
    (re.compile(r"(?im)\b(?:set-cookie|cookie)\s*:[^\r\n]*"), "[REDACTED_COOKIE]"),
    (re.compile(r"(?i)\bbasic[ \t]+[a-z0-9/+_-]{8,}={0,2}"), "Basic [REDACTED]"),
    (re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/?#@]+@[^\s]+"), "[REDACTED_DSN]"),
    (re.compile(r"(?a:\b)(?:AKIA|ASIA)[A-Z0-9]{16}(?a:\b)"), "[REDACTED_ACCESS_KEY]"),
    (
        re.compile(r"(?:gh[pousr]_|github_pat_|xox[baprs]-|AIza)[A-Za-z0-9_-]{10,}"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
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
