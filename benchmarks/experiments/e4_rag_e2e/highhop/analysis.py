"""Pure content-free analytics for the five-arm high-hop run."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from math import isfinite
from statistics import fmean
from typing import Any

from benchmarks.public_rag.scenario_metrics import paired_group_ci
from benchmarks.public_rag.scifact_report import quantile

ARMS = ("R1", "R3", "R6b", "R6b-cot", "R6b-think")
COMPARISONS = (
    ("R6b", "R3"),
    ("R6b-cot", "R6b"),
    ("R6b-think", "R6b"),
    ("R6b-think", "R1"),
)
_TRUNCATION_REASONS = frozenset({"length", "max_tokens", "max_output_tokens", "token_limit"})
_METRICS = (
    "query_id",
    "group_id",
    "hop",
    "arm",
    "answer_em",
    "answer_f1",
    "model_visible_complete_evidence_coverage",
    "latency_ms",
    "finish_reason",
    "cost_cny",
)


def analyze(
    scope_rows: Sequence[Mapping[str, Any]],
    result_rows: Sequence[Mapping[str, Any]],
    *,
    seed: int = 20261218,
    bootstrap_samples: int = 5000,
) -> dict[str, Any]:
    """Join normalized results to the frozen scope and compute deterministic summaries.

    Missing rows and ``None`` measurements remain unavailable and do not become zeros.
    Question IDs are joined exactly; out-of-scope rows and scope identity mismatches fail.
    """

    scope = _scope_index(scope_rows)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for index, raw in enumerate(result_rows):
        row = _validate_result(raw, index)
        query_id = row["query_id"]
        if query_id not in scope:
            raise ValueError(f"result query_id is outside frozen scope: {query_id!r}")
        frozen = scope[query_id]
        if row["group_id"] != frozen["group_id"] or row["hop"] != frozen["hop"]:
            raise ValueError(f"result scope identity mismatch for query_id: {query_id!r}")
        key = (query_id, row["arm"])
        if key in by_key:
            raise ValueError(f"duplicate result row for query_id/arm: {key!r}")
        by_key[key] = row

    strata = {
        "all": sorted(scope),
        "3": sorted(qid for qid, row in scope.items() if row["hop"] == 3),
        "4": sorted(qid for qid, row in scope.items() if row["hop"] == 4),
    }
    tables = {
        name: _table(query_ids, scope, by_key, seed=seed, bootstrap_samples=bootstrap_samples)
        for name, query_ids in strata.items()
    }
    return {
        "schema": "highhop-content-free-analysis-v1",
        "scope_cases": len(scope),
        "result_rows": len(by_key),
        "arms": list(ARMS),
        "tables": tables,
        "per_question_occupied_cny": _per_question_costs(scope, by_key),
        "bootstrap": {
            "method": "query-weighted percentile bootstrap over group_id clusters",
            "samples": bootstrap_samples,
            "seed": seed,
            "delta_direction": "left arm minus right arm",
        },
        "content_free": True,
    }


def _scope_index(scope_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    scope: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(scope_rows):
        query_id = row.get("id")
        group_id = row.get("group_id")
        hop = row.get("hops")
        if not isinstance(query_id, str) or not query_id:
            raise ValueError(f"scope row {index} has invalid id")
        if not isinstance(group_id, str) or not group_id:
            raise ValueError(f"scope row {index} has invalid group_id")
        if isinstance(hop, bool) or hop not in {3, 4}:
            raise ValueError(f"scope row {index} has unsupported hops")
        if query_id in scope:
            raise ValueError(f"duplicate scope id: {query_id!r}")
        scope[query_id] = {"group_id": group_id, "hop": hop}
    return scope


def _validate_result(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    missing = [key for key in _METRICS if key not in raw]
    if missing:
        raise ValueError(f"result row {index} is missing fields: {missing}")
    query_id, group_id, arm, hop = (
        raw["query_id"],
        raw["group_id"],
        raw["arm"],
        raw["hop"],
    )
    if not isinstance(query_id, str) or not query_id:
        raise ValueError(f"result row {index} has invalid query_id")
    if not isinstance(group_id, str) or not group_id:
        raise ValueError(f"result row {index} has invalid group_id")
    if arm not in ARMS:
        raise ValueError(f"result row {index} has unknown arm: {arm!r}")
    if isinstance(hop, bool) or hop not in {3, 4}:
        raise ValueError(f"result row {index} has unsupported hop")

    result = dict(raw)
    result["answer_em"] = _optional_unit_interval(raw["answer_em"], "answer_em", index)
    result["answer_f1"] = _optional_unit_interval(raw["answer_f1"], "answer_f1", index)
    result["model_visible_complete_evidence_coverage"] = _optional_unit_interval(
        raw["model_visible_complete_evidence_coverage"],
        "model_visible_complete_evidence_coverage",
        index,
    )
    result["latency_ms"] = _optional_nonnegative_number(raw["latency_ms"], "latency_ms", index)
    result["cost_cny"] = _optional_cost(raw["cost_cny"], index)
    finish_reason = raw["finish_reason"]
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise ValueError(f"result row {index} has invalid finish_reason")
    return result


def _optional_unit_interval(value: Any, field: str, index: int) -> float | None:
    if value is None:
        return None
    number = float(value) if isinstance(value, bool) else _finite_number(value, field, index)
    if not 0 <= number <= 1:
        raise ValueError(f"result row {index} {field} must be between 0 and 1")
    return number


def _optional_nonnegative_number(value: Any, field: str, index: int) -> float | None:
    if value is None:
        return None
    number = _finite_number(value, field, index)
    if number < 0:
        raise ValueError(f"result row {index} {field} must be non-negative")
    return number


def _finite_number(value: Any, field: str, index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"result row {index} {field} must be a finite number or None")
    return float(value)


def _optional_cost(value: Any, index: int) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(
            f"result row {index} cost_cny must be a finite non-negative amount"
        ) from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"result row {index} cost_cny must be a finite non-negative amount")
    return amount


def _table(
    query_ids: list[str],
    scope: Mapping[str, Mapping[str, Any]],
    rows: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    seed: int,
    bootstrap_samples: int,
) -> dict[str, Any]:
    arm_tables = {}
    for arm in ARMS:
        selected = [rows[(qid, arm)] for qid in query_ids if (qid, arm) in rows]
        coverage = [
            row["model_visible_complete_evidence_coverage"]
            for row in selected
            if row["model_visible_complete_evidence_coverage"] is not None
        ]
        em = [row["answer_em"] for row in selected if row["answer_em"] is not None]
        f1 = [row["answer_f1"] for row in selected if row["answer_f1"] is not None]
        finish_known = [row for row in selected if row["finish_reason"] is not None]
        truncated = [
            row
            for row in finish_known
            if row["finish_reason"].strip().casefold() in _TRUNCATION_REASONS
        ]
        latencies = [row["latency_ms"] for row in selected if row["latency_ms"] is not None]
        costs = [row["cost_cny"] for row in selected if row["cost_cny"] is not None]
        arm_tables[arm] = {
            "scope_n": len(query_ids),
            "result_n": len(selected),
            "complete_evidence_coverage": {
                "mean": fmean(coverage) if coverage else None,
                "complete_n": sum(value == 1 for value in coverage),
                "observed_n": len(coverage),
                "scope_n": len(query_ids),
            },
            "scorables_n": sum(
                row["answer_em"] is not None and row["answer_f1"] is not None for row in selected
            ),
            "answer_em": {
                "mean": fmean(em) if em else None,
                "n": len(em),
                "scope_n": len(query_ids),
            },
            "answer_f1": {
                "mean": fmean(f1) if f1 else None,
                "n": len(f1),
                "scope_n": len(query_ids),
            },
            "truncation": {
                "truncated_n": len(truncated),
                "finish_reason_n": len(finish_known),
                "rate": len(truncated) / len(finish_known) if finish_known else None,
                "density_per_100_scope_cases": (
                    100 * len(truncated) / len(query_ids) if query_ids else None
                ),
            },
            "latency_ms": {
                "p95": quantile(latencies, 0.95),
                "n": len(latencies),
                "scope_n": len(query_ids),
            },
            "cost_cny": {
                "observed_total": _decimal_text(sum(costs, Decimal(0))),
                "observed_n": len(costs),
                "missing_n": len(query_ids) - len(costs),
                "mean_per_observed_query": (
                    _decimal_text(sum(costs, Decimal(0)) / len(costs)) if costs else None
                ),
            },
        }

    comparisons = []
    for comparison_index, (left, right) in enumerate(COMPARISONS):
        metric_results = {}
        for metric_index, metric in enumerate(("answer_em", "answer_f1")):
            paired_rows = []
            for qid in query_ids:
                left_row = rows.get((qid, left))
                right_row = rows.get((qid, right))
                if (
                    left_row is None
                    or right_row is None
                    or left_row[metric] is None
                    or right_row[metric] is None
                ):
                    continue
                paired_rows.append(
                    {
                        "query_id": qid,
                        "group_id": scope[qid]["group_id"],
                        "arms": {
                            right: {metric: right_row[metric]},
                            left: {metric: left_row[metric]},
                        },
                    }
                )
            ci = None
            if paired_rows:
                ci = paired_group_ci(
                    paired_rows,
                    metric,
                    baseline_arm=right,
                    candidate_arm=left,
                    seed=seed + comparison_index * 10 + metric_index,
                    samples=bootstrap_samples,
                )
            metric_results[metric] = {
                "paired_n": len(paired_rows),
                "groups_n": ci["groups"] if ci else 0,
                "delta": ci["difference"] if ci else None,
                "ci95": [ci["ci_low"], ci["ci_high"]] if ci else None,
                "inference_valid": ci["inference_valid"] if ci else False,
            }
        comparisons.append({"comparison": f"{left}-{right}", "metrics": metric_results})
    return {"scope_n": len(query_ids), "arms": arm_tables, "comparisons": comparisons}


def _per_question_costs(
    scope: Mapping[str, Mapping[str, Any]],
    rows: Mapping[tuple[str, str], Mapping[str, Any]],
) -> list[dict[str, Any]]:
    totals = []
    for query_id, frozen in sorted(scope.items()):
        arm_costs = {
            arm: rows[(query_id, arm)]["cost_cny"] if (query_id, arm) in rows else None
            for arm in ARMS
        }
        known = [amount for amount in arm_costs.values() if amount is not None]
        complete = len(known) == len(ARMS)
        observed_total = sum(known, Decimal(0))
        totals.append(
            {
                "query_id": query_id,
                "group_id": frozen["group_id"],
                "hop": frozen["hop"],
                "occupied_cny": _decimal_text(observed_total) if complete else None,
                "observed_cost_cny": _decimal_text(observed_total),
                "cost_complete": complete,
                "cost_observed_arms_n": len(known),
                "arm_costs_cny": {
                    arm: _decimal_text(value) if value is not None else None
                    for arm, value in arm_costs.items()
                },
            }
        )
    return totals


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


__all__ = ["ARMS", "COMPARISONS", "analyze"]
