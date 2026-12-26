"""Descriptive CTX43 metrics for scored tasks grouped by strategy and window."""

from collections import defaultdict
from fractions import Fraction

from scripts.ctx43_cost import _cny, _latency, _number

_FLAGS = ("passed", "complete", "forbidden", "should_refuse", "refused")
_COUNTS = ("required_kept", "required_total", "attempts", "violations", "before", "estimated")
_TOKENS = ("input_tokens", "output_tokens")
_MEASUREMENTS = ("cost_cny", "first_ms", "elapsed_ms")


def _validate(row: dict) -> None:
    if not isinstance(row["strategy"], str) or not row["strategy"].strip():
        raise ValueError("strategy must be a non-empty string")
    for key in _FLAGS:
        if type(row[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    for key in ("window", *_COUNTS, *_TOKENS):
        if key in _TOKENS and row[key] is None:
            continue
        if type(row[key]) is not int or row[key] < 0:
            raise ValueError(f"{key} must be a non-negative integer")
    if row["required_kept"] > row["required_total"]:
        raise ValueError("required_kept exceeds required_total")
    for key in _MEASUREMENTS:
        if row[key] is not None:
            _number(key, row[key])
    first, elapsed = row["first_ms"], row["elapsed_ms"]
    if first is not None and elapsed is not None and first > elapsed:
        raise ValueError("first_ms exceeds elapsed_ms")


def _group(rows: list[dict]) -> dict:
    n = len(rows)
    passed = sum(row["passed"] for row in rows)
    totals = {key: sum(row[key] for row in rows) for key in _COUNTS}
    required, before = totals["required_total"], totals["before"]
    expected = sum(row["should_refuse"] for row in rows)
    correct = sum(row["should_refuse"] and row["refused"] for row in rows)
    observed = {
        key: sum(row[key] is not None for row in rows) for key in (*_TOKENS, *_MEASUREMENTS)
    }
    latency = _latency(rows)
    result = {
        "strategy": rows[0]["strategy"],
        "window": rows[0]["window"],
        "n": n,
        "passed": passed,
        "pass_rate": passed / n,
        "complete_rate": sum(row["complete"] for row in rows) / n,
        **totals,
        "required_rate": totals["required_kept"] / required if required else None,
        "forbidden_rate": sum(row["forbidden"] for row in rows) / n,
        "should_refuse": expected,
        "correct_refusals": correct,
        "refusal_rate": correct / expected if expected else None,
        "compression_ratio": totals["estimated"] / before if before else None,
        "coverage": {key: count / n for key, count in observed.items()},
        "first_p50_ms": latency["first_ms"]["p50"],
        "first_p95_ms": latency["first_ms"]["p95"],
        "elapsed_p50_ms": latency["elapsed_ms"]["p50"],
        "elapsed_p95_ms": latency["elapsed_ms"]["p95"],
    }
    for key in _TOKENS:
        known = sum(row[key] for row in rows if row[key] is not None) if observed[key] else None
        result[f"known_{key}"] = known
        result[key] = known if observed[key] == n else None

    costs = [Fraction(str(row["cost_cny"])) for row in rows if row["cost_cny"] is not None]
    known_cost = sum(costs, Fraction()) if costs else None
    cost = known_cost if len(costs) == n else None
    result["known_cost_cny"] = _cny(known_cost)
    result["cost_cny"] = _cny(cost)
    result["cost_per_success_cny"] = _cny(cost / passed) if passed and cost is not None else None
    return result


def describe(rows: list[dict]) -> list[dict]:
    """Each row covers one task, including all attempts, even on failure.

    Refusal rate conditions on tasks requiring refusal. Compression is the
    remaining estimated input fraction. Coverage is the observed fraction per
    measurement. Percentiles use observed values, totals require full coverage,
    and known_* subtotals include only observed values. Undefined rates are None.
    """
    groups = defaultdict(list)
    for row in rows:
        _validate(row)
        groups[row["strategy"], row["window"]].append(row)
    return [_group(groups[key]) for key in sorted(groups)]
