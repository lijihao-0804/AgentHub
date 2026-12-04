"""Numeric tolerance scorer (V2-3h / CLOSE-06).

`answer-normalize-v2` preserves inner digits/units (does not collapse "1 5" -> "15"), and
NUMERIC_TOLERANCE compares parsed values with unit conversion and abs/rel tolerance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_UNIT_FACTORS = {
    "": 1.0,
    "m": 1.0,
    "km": 1000.0,
    "cm": 0.01,
    "mm": 0.001,
    "g": 1.0,
    "kg": 1000.0,
    "s": 1.0,
    "ms": 0.001,
    "usd": 1.0,
    "%": 1.0,
}
_NUMBER_RE = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*([a-zA-Z%]*)\s*$")


@dataclass(frozen=True)
class ParsedNumber:
    value: float
    unit: str


def normalize_v2(text: str) -> str:
    """Preserve inner digits/spaces/units; trim only outer whitespace/punctuation."""
    return str(text).strip().strip("。．.!！?？,，;；:：、\"'“”‘’()（）[]【】")


def parse_number(text: str) -> ParsedNumber | None:
    match = _NUMBER_RE.match(str(text))
    if not match:
        return None
    unit = match.group(2).lower()
    if unit not in _UNIT_FACTORS:
        return None
    return ParsedNumber(value=float(match.group(1)), unit=unit)


def numeric_match(
    observed: str,
    expected: str,
    *,
    abs_tol: float = 0.0,
    rel_tol: float = 0.0,
) -> bool:
    left = parse_number(observed)
    right = parse_number(expected)
    if left is None or right is None:
        return False
    observed_value = left.value * _UNIT_FACTORS[left.unit]
    expected_value = right.value * _UNIT_FACTORS[right.unit]
    return abs(observed_value - expected_value) <= max(
        abs_tol, rel_tol * abs(expected_value)
    )
