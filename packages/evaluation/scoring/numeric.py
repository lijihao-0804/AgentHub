"""Numeric tolerance scorer (V2-3h / CLOSE-06).

Numeric equivalence is dimension-aware: a length never matches a mass/time/currency/ratio.
The parser accepts a real final answer such as ``"1000 m"`` and validates finite tolerances.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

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


# v2 keeps the v1 dimensions and decimal conversion factors. Never multiply
# with a binary float or round via the process-wide Decimal context.
_EXACT_UNITS = {
    unit: (dimension, Fraction(str(factor)))
    for unit, (dimension, factor) in _UNIT_DEFINITIONS.items()
}
_MAX_LITERAL_LENGTH = 128
_MAX_INTEGER_BITS = (10**_MAX_LITERAL_LENGTH - 1).bit_length()
_EXACT_NUMBER = re.compile(
    r"[ \t]*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?)"
    r"[ \t]*([a-zA-Z%]*)[ \t]*"
)


def _unit_v2(raw: object) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str) or len(raw) > 16:
        raise ValueError("NUMERIC_UNIT_INVALID")
    unit = raw.strip(" \t")
    # ISO currency spelling is unambiguous. SI prefixes are case sensitive.
    if unit == "USD":
        return "usd"
    if unit not in _EXACT_UNITS:
        raise ValueError("NUMERIC_UNIT_INVALID")
    return unit


def _quantity_v2(raw: object, declared_unit: object = None) -> tuple[str, Fraction]:
    # Bound conversion before rendering integers or expanding decimal exponents.
    if type(raw) is int and raw.bit_length() > _MAX_INTEGER_BITS:
        raise ValueError("NUMERIC_VALUE_INVALID")
    # Above the safe integer range a JSON float may already alias a neighbour.
    if type(raw) is float and (not math.isfinite(raw) or abs(raw) >= 2**53):
        raise ValueError("NUMERIC_VALUE_INVALID")
    if type(raw) not in (str, int, float):
        raise ValueError("NUMERIC_VALUE_INVALID")
    text = str(raw)
    match = _EXACT_NUMBER.fullmatch(text) if len(text) <= 160 else None
    if not match or len(match[1]) > _MAX_LITERAL_LENGTH:
        raise ValueError("NUMERIC_VALUE_INVALID")
    inline = _unit_v2(match[2])
    declared = _unit_v2(declared_unit)
    if inline and declared and inline != declared:
        raise ValueError("NUMERIC_UNIT_CONFLICT")
    dimension, factor = _EXACT_UNITS[inline or declared]
    return dimension, Fraction(Decimal(match[1])) * factor


def _tolerance_v2(raw: object) -> Fraction:
    dimension, value = _quantity_v2(raw)
    if dimension != "dimensionless" or value < 0:
        raise ValueError("NUMERIC_TOLERANCE_INVALID")
    return value


def numeric_match_v2(
    observed: object,
    expected: object,
    *,
    observed_unit: object = None,
    expected_unit: object = None,
    abs_tol: object = 0,
    rel_tol: object = 0,
) -> bool:
    """Invalid reference data is unscorable. An invalid submitted answer fails."""
    dimension, target = _quantity_v2(expected, expected_unit)
    limit = max(_tolerance_v2(abs_tol), _tolerance_v2(rel_tol) * abs(target))
    try:
        actual_dimension, actual = _quantity_v2(observed, observed_unit)
    except ValueError:
        return False
    return actual_dimension == dimension and abs(actual - target) <= limit
