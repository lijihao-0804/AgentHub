"""Offline measurement of physical attempts. Prices are CNY per million tokens."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from fractions import Fraction
from typing import Any


def _number(name: str, value: object) -> None:
    if type(value) not in (int, float) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")


def _cost(row: Mapping[str, Any]) -> Fraction | None:
    if row["input_tokens"] is None or row["output_tokens"] is None:
        return None
    return (
        row["input_tokens"] * Fraction(str(row["price_in"]))
        + row["output_tokens"] * Fraction(str(row["price_out"]))
    ) / 1_000_000


def _cny(amount: Fraction | None) -> float | None:
    if amount is None:
        return None
    try:
        value = float(amount)
    except OverflowError as exc:
        raise ValueError("cost exceeds numeric range") from exc
    if amount and not value:
        raise ValueError("cost below numeric range")
    return value


def usage_row(
    *,
    estimated: int,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None,
    first_ms: float | None,
    elapsed_ms: float,
    price_in: float = 2,
    price_out: float = 8,
) -> dict:
    """Record one attempt. Cached tokens are included in billed input at full price."""
    counts = {
        "estimated": estimated,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
    }
    for name, count in counts.items():
        if count is None and name != "estimated":
            continue
        if type(count) is not int or count < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if input_tokens is not None and cached_tokens is not None and cached_tokens > input_tokens:
        raise ValueError("cached_tokens exceeds input_tokens")
    _number("price_in", price_in)
    _number("price_out", price_out)
    _number("elapsed_ms", elapsed_ms)
    if first_ms is not None:
        _number("first_ms", first_ms)
        if first_ms > elapsed_ms:
            raise ValueError("first_ms exceeds elapsed_ms")
    row = {
        **counts,
        "first_ms": first_ms,
        "elapsed_ms": elapsed_ms,
        "price_in": price_in,
        "price_out": price_out,
    }
    return {**row, "cost_cny": _cny(_cost(row))}


def _latency(rows: list[dict]) -> dict:
    """Use the linear interpolation convention of packages.evaluation.metrics.percentile."""

    def distribution(key: str) -> dict:
        values = sorted(row[key] for row in rows if row[key] is not None)

        def percentile(rank: float) -> float | None:
            if not values:
                return None
            position = (len(values) - 1) * rank
            lower, upper = math.floor(position), math.ceil(position)
            return values[lower] + (values[upper] - values[lower]) * (position - lower)

        return {"observed": len(values), "p50": percentile(0.50), "p95": percentile(0.95)}

    return {
        "attempts": len(rows),
        "first_ms": distribution("first_ms"),
        "elapsed_ms": distribution("elapsed_ms"),
    }


def summarize_usage(rows: Iterable[Mapping[str, Any]]) -> dict:
    """Pass one usage_row per attempt, optionally augmented with stage, failed, useful_output.

    Omitted/None flags leave their category total unknown. Categories can overlap.
    Cache partitions use observed hits (>0), misses (0), or missing telemetry.
    first_ms is the caller's first valid output time; absent observations stay absent.
    """
    attempts: list[dict] = []
    stages: dict[str, list[dict]] = defaultdict(list)
    caches: dict[str, list[dict]] = {"cold": [], "warm": [], "unknown": []}
    for source in rows:
        fields = dict(source)
        stage = fields.pop("stage", "unknown")
        failed = fields.pop("failed", None)
        useful = fields.pop("useful_output", None)
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("stage must be a non-empty string")
        if any(flag is not None and type(flag) is not bool for flag in (failed, useful)):
            raise ValueError("failed and useful_output require booleans or None")
        reported = fields.pop("cost_cny")
        row = usage_row(**fields)
        if reported is not None:
            _number("cost_cny", reported)
        if reported != row["cost_cny"]:
            raise ValueError("cost_cny disagrees with usage and prices")
        row.update(failed=failed, useful_output=useful, amount=_cost(row))
        cached = row["cached_tokens"]
        bucket = "unknown" if cached is None else "warm" if cached else "cold"
        caches[bucket].append(row)
        stages[stage].append(row)
        attempts.append(row)

    def total(key: str) -> int | None:
        values = [row[key] for row in attempts]
        return None if not values or None in values else sum(values)

    def category(flag: str, match: bool) -> float | None:
        amount = Fraction()
        for row in attempts:
            if row[flag] is None:
                return None
            if row[flag] is match:
                if row["amount"] is None:
                    return None
                amount += row["amount"]
        return _cny(amount) if attempts else None

    costs = [row["amount"] for row in attempts if row["amount"] is not None]
    known = _cny(sum(costs, Fraction())) if costs else None
    return {
        "attempts": len(attempts),
        "estimated": total("estimated"),
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "cached_tokens": total("cached_tokens"),
        "unknown_cost_attempts": len(attempts) - len(costs),
        "known_cost_cny": known,
        "cost_cny": known if len(costs) == len(attempts) else None,
        "failed_cost_cny": category("failed", True),
        "no_useful_output_cost_cny": category("useful_output", False),
        "latency_by_stage": {key: _latency(group) for key, group in stages.items()},
        "latency_by_cache": {key: _latency(group) for key, group in caches.items()},
    }
