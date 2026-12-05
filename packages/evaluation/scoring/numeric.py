"""Numeric tolerance scorer (V2-3h / CLOSE-06).

Numeric equivalence is dimension-aware: a length never matches a mass/time/currency/ratio.
The parser accepts a real final answer such as ``"1000 m"`` and validates finite tolerances.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# unit -> (physical dimension, factor to canonical unit)
_UNIT_DEFINITIONS: dict[str, tuple[str, float]] = {
    "": ("dimensionless", 1.0),
    "m": ("length", 1.0),
    "km": ("length", 1000.0),
    "cm": ("length", 0.01),
    "mm": ("length", 0.001),
    "g": ("mass", 1.0),
    "kg": ("mass", 1000.0),
    "s": ("time", 1.0),
    "ms": ("time", 0.001),
    "usd": ("currency", 1.0),
    "%": ("ratio", 1.0),
}
_NUMBER_RE = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*([a-zA-Z%]*)\s*$")


@dataclass(frozen=True)
class ParsedNumber:
    value: float
    unit: str

    @property
    def dimension(self) -> str:
        return _UNIT_DEFINITIONS[self.unit][0]

    @property
    def canonical_value(self) -> float:
        return self.value * _UNIT_DEFINITIONS[self.unit][1]


def normalize_v2(text: str) -> str:
    """Preserve inner digits/spaces/units; trim only outer whitespace/punctuation."""
    return str(text).strip().strip("。．.!！?？,，;；:：、\\\"'“”‘’()（）[]【】")


def parse_number(text: str) -> ParsedNumber | None:
    match = _NUMBER_RE.match(str(text))
    if not match:
        return None
    unit = match.group(2).lower()
    if unit not in _UNIT_DEFINITIONS:
        return None
    value = float(match.group(1))
    if not math.isfinite(value):
        return None
    return ParsedNumber(value=value, unit=unit)


def numeric_match(
    observed: str,
    expected: str,
    *,
    abs_tol: float = 0.0,
    rel_tol: float = 0.0,
) -> bool:
    if not math.isfinite(abs_tol) or abs_tol < 0 or not math.isfinite(rel_tol) or rel_tol < 0:
        raise ValueError("NUMERIC_TOLERANCE_INVALID")
    left = parse_number(observed)
    right = parse_number(expected)
    if left is None or right is None:
        return False
    # A metre can never match a kilogram or a dollar, even if the numbers are equal.
    if left.dimension != right.dimension:
        return False
    observed_value = left.canonical_value
    expected_value = right.canonical_value
    return abs(observed_value - expected_value) <= max(
        abs_tol, rel_tol * abs(expected_value)
    )
