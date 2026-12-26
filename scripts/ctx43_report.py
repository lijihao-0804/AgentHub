"""Descriptive CTX43 metrics for scored tasks grouped by strategy and window."""

from collections import Counter, defaultdict
from fractions import Fraction

from scripts.ctx43_cost import _cny, _latency, _number

_FLAGS = ("passed", "complete", "forbidden", "should_refuse", "refused")
_COUNTS = ("required_kept", "required_total", "attempts", "violations", "before", "estimated")
_TOKENS = ("input_tokens", "output_tokens")
_MEASUREMENTS = ("cost_cny", "first_ms", "elapsed_ms")
_FALLBACKS = ("timeout", "invalid", "stale", "budget", "lease", "unavailable")


def _validate(row: dict) -> None:
    if not isinstance(row["strategy"], str) or not row["strategy"].strip():
        raise ValueError("strategy must be a non-empty string")
    for key in _FLAGS:
        if type(row[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    exact = row.get("correct_refusal")
    if exact is not None and type(exact) is not bool:
        raise ValueError("correct_refusal must be boolean or None")
    if exact and not (row["should_refuse"] and row["refused"]):
        raise ValueError("correct_refusal requires an expected and observed refusal")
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


def _refusals(rows: list[dict]) -> dict:
    expected = [row for row in rows if row["should_refuse"]]
    total = len(expected)
    refused = sum(row["refused"] for row in rows)
    matched = sum(row["refused"] for row in expected)
    exact = [row["correct_refusal"] for row in expected if row.get("correct_refusal") is not None]
    correct = sum(exact) if len(exact) == total else None
    return {
        "refused": refused,
        "overall_refusal_rate": refused / len(rows),
        "should_refuse": total,
        "refused_when_required": matched,
        "refusal_rate": matched / total if total else None,
        "correct_refusals": correct,
        "correct_refusal_rate": correct / total if total and correct is not None else None,
        "correct_refusal_coverage": len(exact) / total if total else None,
    }


def _compression(rows: list[dict]) -> dict:
    # Dispatch and fallback are independent. A budget fallback can precede a call.
    attempts = usage_rows = fallback_rows = passed = 0
    reasons = Counter()
    for row in rows:
        usage = row.get("usage")
        if isinstance(usage, list) and all(
            isinstance(item, dict) and item.get("stage") in ("answer", "summary") for item in usage
        ):
            usage_rows += 1
            attempts += sum(item["stage"] == "summary" for item in usage)
        record = row.get("record")
        compression = record.get("compression") if isinstance(record, dict) else None
        if not isinstance(compression, dict) or "fallback" not in compression:
            continue
        reason = compression["fallback"]
        if reason is not None:
            if reason not in _FALLBACKS:
                continue
            reasons[reason] += 1
            passed += row["passed"]
        fallback_rows += 1

    n = len(rows)
    complete = fallback_rows == n
    count = sum(reasons.values())
    return {
        "summary_attempts": attempts if usage_rows == n else None,
        "summary_attempts_coverage": usage_rows / n,
        "fallback_coverage": fallback_rows / n,
        "fallback_counts": dict(sorted(reasons.items())) if complete else None,
        "fallback_total": count if complete else None,
        "fallback_passed": passed if complete else None,
        "fallback_pass_rate": passed / count if complete and count else None,
    }


def _group(rows: list[dict]) -> dict:
    n = len(rows)
    passed = sum(row["passed"] for row in rows)
    totals = {key: sum(row[key] for row in rows) for key in _COUNTS}
    required, before = totals["required_total"], totals["before"]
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
        **_refusals(rows),
        **_compression(rows),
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

    refusal_rate counts any refusal on tasks requiring one. correct_refusal_rate
    requires the exact action on those tasks, independently of task success.
    Fallback outcomes use all tasks with an explicit reason, including failures.
    Missing telemetry makes the affected aggregate unknown. Compression is the
    remaining estimated input fraction. Coverage is the observed fraction per
    measurement. Percentiles use observed values, totals require full coverage,
    and known_* subtotals include only observed values. Undefined rates are None.
    """
    groups = defaultdict(list)
    for row in rows:
        _validate(row)
        groups[row["strategy"], row["window"]].append(row)
    return [_group(groups[key]) for key in sorted(groups)]
