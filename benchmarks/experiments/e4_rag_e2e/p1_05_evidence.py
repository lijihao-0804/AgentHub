"""Publish sanitized P1-05 evidence from a completed provider run.

The helper reads only ``manifest.json``, ``pilot.json``, ``summary.json`` and
``ledger.jsonl``. It never reads ``scores.jsonl`` or any other per-trial result
file. Ledger events are projected to aggregate accounting and attempt counters,
so generated text and per-query identifiers are not copied into published
evidence. Outputs are written only after the formal run is ``SUCCEEDED`` and
the durable ledger reconciles with the summary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

EXPERIMENT = "P1-05"
FORMAL_SCHEMA = "p1-05-e45-formal-evidence-v1"
PILOT_SCHEMA = "p1-05-e45-pilot-evidence-v1"
FORMAL_SUMMARY_SCHEMA = "p1-05-e45-summary-v1"
PILOT_ARTIFACT_SCHEMA = "p1-05-e45-pilot-v1"
RUN_MANIFEST_SCHEMA = "p1-05-e45-run-v1"
EXPECTED_ARMS = ("R1", "R4.1", "R4.2", "R3")
EXPECTED_CASES = 100
EXPECTED_PILOT_CASES = 10
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EVIDENCE_DIR = ROOT / "docs" / "reviews" / "evidence" / "exp-e45"
FORMAL_FILENAME = "p1_05_formal_100.json"
PILOT_FILENAME = "p1_05_pilot_10.json"
PARETO_FILENAME = "p1_05_pareto.svg"

_SUMMARY_KEYS = (
    "schema",
    "status",
    "experiment",
    "build_sha",
    "scope",
    "cases",
    "groups",
    "arms",
    "concurrency",
    "timeout_seconds",
    "model",
    "selector",
    "max_cny",
    "bootstrap",
    "metrics",
    "paired_comparisons",
    "pareto",
    "cost",
)
_MANIFEST_KEYS = (
    "schema",
    "experiment",
    "build_sha",
    "scope",
    "cases",
    "groups",
    "arms",
    "candidate_artifact_sha256",
    "candidate_sha256",
    "candidate_protocol",
    "candidate_status",
    "source_sha256",
    "raw_data_sha256",
    "raw_data_bytes",
    "route_artifact_sha256",
    "route_trigger_counts",
    "generation",
    "selector",
    "pricing",
    "max_cny",
    "timeout_seconds",
    "retry",
    "concurrency",
    "bootstrap",
)
_PILOT_KEYS = (
    "schema",
    "status",
    "experiment",
    "build_sha",
    "scope",
    "pilot_mode",
    "concurrency",
    "timeout_seconds",
    "cases",
    "case_ids",
    "cost_cny",
    "method",
    "average_pilot_case_cost_cny",
    "projected_confirmation_cost_cny",
    "projected_total_cost_cny",
    "max_cny",
    "within_budget",
    "remaining_budget_after_pilot_cny",
    "projected_budget_after_confirmation_cny",
    "pilot_counted_once_in_confirmation",
    "ledger_after_pilot",
    "metrics",
    "paid_api_calls",
)
_DISALLOWED_OUTPUT_KEYS = frozenset(
    {
        "answer",
        "body",
        "content",
        "gold",
        "messages",
        "paragraphs",
        "prompt",
        "prompts",
        "question",
        "questions",
        "raw_text",
        "response",
        "responses",
        "scores_jsonl",
        "text",
    }
)
_EXCLUDED_RUN_ARTIFACTS = (
    "pilot_partial_scores.jsonl",
    "pilot_scores.jsonl",
    "confirmation_partial_scores.jsonl",
    "scores.jsonl",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            payload = json.loads(line)
            if not isinstance(payload, dict):
                raise ValueError(f"{path.name}:{line_number} must be a JSON object")
            rows.append(payload)
    return rows


def _decimal(value: Any, label: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be a finite decimal") from exc
    if not amount.is_finite():
        raise ValueError(f"{label} must be a finite decimal")
    return amount


def _decimal_eq(left: Decimal, right: Decimal, label: str) -> None:
    if left != right:
        raise ValueError(f"ledger reconciliation failed for {label}: {left} != {right}")


def _allowlisted(payload: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    return {key: payload[key] for key in keys if key in payload}


def _assert_safe_output(value: Any, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key) in _DISALLOWED_OUTPUT_KEYS:
                raise ValueError(f"disallowed output key at {path}.{key}")
            _assert_safe_output(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_safe_output(item, f"{path}[{index}]")


def _count_map(counter: Mapping[Any, int]) -> dict[str, int]:
    return {
        ("null" if key is None else str(key)): int(value)
        for key, value in sorted(
            counter.items(), key=lambda item: ("null" if item[0] is None else str(item[0]))
        )
    }


def _nearest_rank(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return ordered[index]


def _parse_logical_key(
    logical_key: Any,
    *,
    allowed_scopes: set[str],
    arms: tuple[str, ...],
) -> tuple[str, str, str, str]:
    if not isinstance(logical_key, str) or not logical_key:
        raise ValueError("ledger logical_key must be a non-empty string")
    parts = logical_key.split("/")
    if len(parts) != 4:
        raise ValueError("ledger logical_key must have four slash-separated parts")
    scope, query_id, arm, stage = parts
    if scope not in allowed_scopes:
        raise ValueError("ledger logical_key has an unknown scope")
    if not query_id:
        raise ValueError("ledger logical_key has an empty query identifier")
    if arm not in arms:
        raise ValueError("ledger logical_key has an unknown arm")
    if stage not in {"answer", "selector"}:
        raise ValueError("ledger logical_key has an unknown stage")
    return scope, query_id, arm, stage


def _empty_stage_stats() -> dict[str, Any]:
    return {
        "logical_calls": 0,
        "physical_attempts": 0,
        "settle_events": 0,
        "locked_events": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_cny": "0",
        "status_counts": {},
    }


def _aggregate_terminal_events(
    records: Sequence[Mapping[str, Any]], arms: tuple[str, ...]
) -> tuple[dict[str, dict[str, dict[str, Any]]], Decimal, int, int]:
    buckets: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for record in records:
        buckets[(str(record["arm"]), str(record["stage"]))].append(record)

    result: dict[str, dict[str, dict[str, Any]]] = {}
    for arm in arms:
        result[arm] = {}
        for stage, output_key in (
            ("answer", "answer_stage"),
            ("selector", "selector_stage"),
        ):
            chosen = buckets.get((arm, stage), [])
            if not chosen:
                result[arm][output_key] = _empty_stage_stats()
                continue
            statuses = Counter(str(record["status"]) for record in chosen)
            result[arm][output_key] = {
                "logical_calls": len({record["logical_key"] for record in chosen}),
                "physical_attempts": len(chosen),
                "settle_events": sum(record["event"] == "settle" for record in chosen),
                "locked_events": sum(
                    record["event"] == "locked_no_retry" for record in chosen
                ),
                "input_tokens": sum(
                    int(record["input_tokens"])
                    for record in chosen
                    if record["input_tokens"] is not None
                ),
                "output_tokens": sum(
                    int(record["output_tokens"])
                    for record in chosen
                    if record["output_tokens"] is not None
                ),
                "cost_cny": str(
                    sum((record["cost"] for record in chosen), Decimal(0))
                ),
                "status_counts": _count_map(statuses),
            }
    total_cost = sum((record["cost"] for record in records), Decimal(0))
    input_tokens = sum(
        int(record["input_tokens"])
        for record in records
        if record["input_tokens"] is not None
    )
    output_tokens = sum(
        int(record["output_tokens"])
        for record in records
        if record["output_tokens"] is not None
    )
    return result, total_cost, input_tokens, output_tokens


def _totals_from_terminal(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    settled = [record for record in records if record["event"] == "settle"]
    locked = [record for record in records if record["event"] == "locked_no_retry"]
    return {
        "reserve_events": len(records),
        "settle_events": len(settled),
        "locked_events": len(locked),
        "pending_reserve_events": 0,
        "pending_reserved_cny": "0",
        "confirmed_usage_cost_cny": str(
            sum((record["cost"] for record in settled), Decimal(0))
        ),
        "locked_unconfirmed_cost_cny": str(
            sum((record["cost"] for record in locked), Decimal(0))
        ),
        "total_occupied_cny": str(
            sum((record["cost"] for record in records), Decimal(0))
        ),
    }


def _ledger_audit(
    rows: Sequence[Mapping[str, Any]],
    *,
    summary: Mapping[str, Any],
    manifest: Mapping[str, Any],
    pilot: Mapping[str, Any],
    arms: tuple[str, ...],
) -> dict[str, Any]:
    allowed_scopes = {str(manifest["scope"]), str(pilot["scope"])}
    reserve_records: list[dict[str, Any]] = []
    terminal_records: list[dict[str, Any]] = []
    reserve_by_key: dict[str, dict[str, Any]] = {}
    terminal_by_key: dict[str, dict[str, Any]] = {}
    reserve_attempts: dict[str, set[int]] = defaultdict(set)
    event_counts: Counter[str] = Counter()
    terminal_statuses: Counter[str] = Counter()
    finish_reasons: Counter[Any] = Counter()
    served_models: Counter[Any] = Counter()
    latencies: list[float] = []

    for index, row in enumerate(rows):
        event = row.get("event")
        if event not in {"reserve", "settle", "locked_no_retry"}:
            raise ValueError(f"ledger row {index} has an unsupported event")
        event_counts[str(event)] += 1
        key = row.get("key")
        logical_key = row.get("logical_key")
        if not isinstance(key, str) or not key:
            raise ValueError(f"ledger row {index} has no attempt key")
        attempt = row.get("attempt")
        if type(attempt) is not int or attempt < 0:
            raise ValueError(f"ledger row {index} has an invalid attempt number")
        scope, query_id, arm, stage = _parse_logical_key(
            logical_key, allowed_scopes=allowed_scopes, arms=arms
        )

        if event == "reserve":
            if key in reserve_by_key:
                raise ValueError(f"ledger row {index} duplicates a reserve attempt")
            amount = _decimal(row.get("amount"), f"ledger row {index} amount")
            record = {
                "event": event,
                "key": key,
                "logical_key": logical_key,
                "attempt": attempt,
                "scope": scope,
                "query_id": query_id,
                "arm": arm,
                "stage": stage,
                "amount": amount,
            }
            reserve_records.append(record)
            reserve_by_key[key] = record
            reserve_attempts[str(logical_key)].add(attempt)
            continue

        if key in terminal_by_key:
            raise ValueError(f"ledger row {index} duplicates a terminal attempt")
        input_tokens = row.get("input_tokens")
        output_tokens = row.get("output_tokens")
        if input_tokens is not None and (
            type(input_tokens) is not int or input_tokens < 0
        ):
            raise ValueError(f"ledger row {index} has invalid input_tokens")
        if output_tokens is not None and (
            type(output_tokens) is not int or output_tokens < 0
        ):
            raise ValueError(f"ledger row {index} has invalid output_tokens")
        latency = row.get("latency_ms")
        if latency is not None:
            if (
                isinstance(latency, bool)
                or not isinstance(latency, (int, float))
                or not math.isfinite(float(latency))
                or float(latency) < 0
            ):
                raise ValueError(f"ledger row {index} has invalid latency_ms")
            latency = float(latency)
        status = str(row.get("status"))
        cost = _decimal(row.get("cost_cny"), f"ledger row {index} cost_cny")
        record = {
            "event": event,
            "key": key,
            "logical_key": logical_key,
            "attempt": attempt,
            "scope": scope,
            "query_id": query_id,
            "arm": arm,
            "stage": stage,
            "status": status,
            "cost": cost,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "latency_ms": latency,
        }
        terminal_records.append(record)
        terminal_by_key[key] = record
        terminal_statuses[status] += 1
        if event == "settle":
            finish_reasons[row.get("finish_reason")] += 1
            served_models[row.get("served_model")] += 1
        if latency is not None:
            latencies.append(latency)

    reserve_keys = set(reserve_by_key)
    terminal_keys = set(terminal_by_key)
    pending_keys = reserve_keys - terminal_keys
    pending_amount = sum(
        (reserve_by_key[key]["amount"] for key in pending_keys), Decimal(0)
    )
    reserve_cost = sum((record["amount"] for record in reserve_records), Decimal(0))
    settled_cost = sum(
        (
            record["cost"]
            for record in terminal_records
            if record["event"] == "settle"
        ),
        Decimal(0),
    )
    locked_cost = sum(
        (
            record["cost"]
            for record in terminal_records
            if record["event"] == "locked_no_retry"
        ),
        Decimal(0),
    )
    total_cost = settled_cost + locked_cost
    total_calls = len({record["logical_key"] for record in reserve_records})
    retries = sum(max(0, len(attempts) - 1) for attempts in reserve_attempts.values())
    attempts_histogram = Counter(
        len(attempts) for attempts in reserve_attempts.values()
    )

    summary_cost = summary["cost"]
    if not (
        len(reserve_records) == int(summary_cost["reserve_events"])
        and len(terminal_records) - int(summary_cost["locked_events"])
        == int(summary_cost["settle_events"])
        and sum(r["event"] == "locked_no_retry" for r in terminal_records)
        == int(summary_cost["locked_events"])
        and len(pending_keys) == int(summary_cost["pending_reserve_events"])
    ):
        raise ValueError("ledger event counts do not reconcile with summary")
    _decimal_eq(
        pending_amount,
        _decimal(summary_cost["pending_reserved_cny"], "pending_reserved_cny"),
        "pending_reserved_cny",
    )
    _decimal_eq(
        settled_cost,
        _decimal(
            summary_cost["confirmed_usage_cost_cny"], "confirmed_usage_cost_cny"
        ),
        "confirmed_usage_cost_cny",
    )
    _decimal_eq(
        locked_cost,
        _decimal(
            summary_cost["locked_unconfirmed_cost_cny"], "locked_unconfirmed_cost_cny"
        ),
        "locked_unconfirmed_cost_cny",
    )
    _decimal_eq(
        total_cost,
        _decimal(summary_cost["total_occupied_cny"], "total_occupied_cny"),
        "total_occupied_cny",
    )
    total_input = sum(
        int(record["input_tokens"])
        for record in terminal_records
        if record["input_tokens"] is not None
    )
    total_output = sum(
        int(record["output_tokens"])
        for record in terminal_records
        if record["output_tokens"] is not None
    )
    if total_input != int(summary_cost["known_prompt_tokens"]):
        raise ValueError("ledger input tokens do not reconcile with summary")
    if total_output != int(summary_cost["known_completion_tokens"]):
        raise ValueError("ledger output tokens do not reconcile with summary")

    pilot_ids = {str(value) for value in pilot["case_ids"]}
    pilot_mode = str(pilot["pilot_mode"])
    if pilot_mode not in {"confirmation_prefix", "disjoint"}:
        raise ValueError("pilot_mode must be confirmation_prefix or disjoint")
    pilot_reserves = [
        record for record in reserve_records if record["query_id"] in pilot_ids
    ]
    pilot_terminals = [
        record for record in terminal_records if record["query_id"] in pilot_ids
    ]
    pilot_audit = _totals_from_terminal(pilot_terminals)
    pilot_audit["reserve_events"] = len(pilot_reserves)
    pilot_audit["physical_attempts"] = len(pilot_terminals)
    pilot_audit["logical_calls"] = len(
        {record["logical_key"] for record in pilot_reserves}
    )
    pilot_audit["input_tokens"] = sum(
        int(record["input_tokens"])
        for record in pilot_terminals
        if record["input_tokens"] is not None
    )
    pilot_audit["output_tokens"] = sum(
        int(record["output_tokens"])
        for record in pilot_terminals
        if record["output_tokens"] is not None
    )
    pilot_ledger = pilot["ledger_after_pilot"]
    for key in (
        "reserve_events",
        "settle_events",
        "locked_events",
        "pending_reserve_events",
    ):
        if int(pilot_audit[key]) != int(pilot_ledger[key]):
            raise ValueError(f"pilot ledger mismatch for {key}")
    for key in (
        "pending_reserved_cny",
        "confirmed_usage_cost_cny",
        "locked_unconfirmed_cost_cny",
        "total_occupied_cny",
    ):
        _decimal_eq(
            _decimal(pilot_audit[key], f"pilot {key}"),
            _decimal(pilot_ledger[key], f"pilot artifact {key}"),
            f"pilot.{key}",
        )
    if int(pilot["paid_api_calls"]) != len(pilot_reserves):
        raise ValueError("pilot paid_api_calls does not reconcile with ledger")
    _decimal_eq(
        _decimal(pilot_audit["total_occupied_cny"], "pilot total"),
        _decimal(pilot["cost_cny"], "pilot cost"),
        "pilot.cost_cny",
    )

    confirmation_records = (
        terminal_records
        if pilot_mode == "confirmation_prefix"
        else [
            record for record in terminal_records if record["query_id"] not in pilot_ids
        ]
    )
    meter_mode = (
        "all_ledger_calls_including_pilot_prefix"
        if pilot_mode == "confirmation_prefix"
        else "non_pilot_confirmation_calls"
    )
    by_arm_stage, confirmation_cost, confirmation_input, confirmation_output = (
        _aggregate_terminal_events(confirmation_records, arms)
    )
    expected_ledger_cost = total_cost
    counted_once = pilot_mode == "confirmation_prefix"
    expected_from_summary = (
        _decimal(summary_cost["confirmation_rows_cost_cny"], "confirmation_rows_cost")
        if counted_once
        else _decimal(pilot["cost_cny"], "pilot cost")
        + _decimal(summary_cost["confirmation_rows_cost_cny"], "confirmation_rows_cost")
    )
    _decimal_eq(
        expected_ledger_cost,
        expected_from_summary,
        "total occupied vs pilot/confirmation accounting",
    )
    if (
        int(summary_cost.get("known_prompt_tokens", total_input)) != total_input
        or int(summary_cost.get("known_completion_tokens", total_output)) != total_output
    ):
        raise ValueError("confirmation token totals do not reconcile with summary")
    _decimal_eq(
        confirmation_cost,
        _decimal(summary_cost["confirmation_rows_cost_cny"], "confirmation_rows_cost"),
        "confirmation_rows_cost_cny",
    )
    if confirmation_input > total_input or confirmation_output > total_output:
        raise ValueError("confirmation token totals exceed full ledger totals")

    for arm in arms:
        arm_metrics = summary["metrics"][arm]
        answer_stats = by_arm_stage[arm]["answer_stage"]
        selector_stats = by_arm_stage[arm]["selector_stage"]
        if answer_stats["logical_calls"] != int(arm_metrics["cases"]):
            raise ValueError(f"ledger answer calls do not reconcile for {arm}")
        physical_attempts = (
            answer_stats["physical_attempts"] + selector_stats["physical_attempts"]
        )
        if physical_attempts != int(arm_metrics["total_physical_attempts"]):
            raise ValueError(f"ledger physical attempts do not reconcile for {arm}")
        if answer_stats["input_tokens"] != int(arm_metrics["answer_prompt_tokens"]):
            raise ValueError(f"ledger answer prompt tokens do not reconcile for {arm}")
        if answer_stats["output_tokens"] != int(arm_metrics["answer_completion_tokens"]):
            raise ValueError(f"ledger answer completion tokens do not reconcile for {arm}")
        if selector_stats["input_tokens"] != int(arm_metrics["selector_prompt_tokens"]):
            raise ValueError(f"ledger selector prompt tokens do not reconcile for {arm}")
        if selector_stats["output_tokens"] != int(
            arm_metrics["selector_completion_tokens"]
        ):
            raise ValueError(
                f"ledger selector completion tokens do not reconcile for {arm}"
            )
        arm_cost = _decimal(answer_stats["cost_cny"], f"{arm} answer cost") + _decimal(
            selector_stats["cost_cny"], f"{arm} selector cost"
        )
        _decimal_eq(
            arm_cost,
            _decimal(arm_metrics["total_cost_cny"], f"{arm} summary cost"),
            f"{arm}.total_cost_cny",
        )
        expected_share = selector_stats["logical_calls"] / int(arm_metrics["cases"])
        if abs(float(arm_metrics["extra_llm_call_share"]) - expected_share) > 1e-12:
            raise ValueError(f"ledger selector share does not reconcile for {arm}")

    route_counts = manifest["route_trigger_counts"]
    if by_arm_stage["R4.1"]["selector_stage"]["logical_calls"] != int(
        route_counts["R4.1"]
    ):
        raise ValueError("ledger R4.1 selector calls do not reconcile with routes")
    if by_arm_stage["R4.2"]["selector_stage"]["logical_calls"] != int(
        route_counts["R4.2"]
    ):
        raise ValueError("ledger R4.2 selector calls do not reconcile with routes")
    if by_arm_stage["R3"]["selector_stage"]["logical_calls"] != int(summary["cases"]):
        raise ValueError("ledger R3 selector calls do not reconcile with cases")
    if by_arm_stage["R1"]["selector_stage"]["logical_calls"] != 0:
        raise ValueError("ledger R1 must not issue selector calls")

    latency_stats: dict[str, Any]
    if latencies:
        ordered = sorted(latencies)
        latency_stats = {
            "count": len(ordered),
            "min": ordered[0],
            "median": ordered[len(ordered) // 2]
            if len(ordered) % 2
            else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2,
            "p95": _nearest_rank(ordered, 0.95),
            "max": ordered[-1],
        }
    else:
        latency_stats = {"count": 0, "min": None, "median": None, "p95": None, "max": None}

    return {
        "source": "ledger.jsonl",
        "event_counts": _count_map(event_counts),
        "physical_attempts": len(reserve_records),
        "terminal_events": len(terminal_records),
        "logical_calls": total_calls,
        "retries": retries,
        "attempts_per_logical_call": _count_map(attempts_histogram),
        "pending_reserve_events": len(pending_keys),
        "pending_reserved_cny": str(pending_amount),
        "reserve_amount_cny": str(reserve_cost),
        "settled_usage_cost_cny": str(settled_cost),
        "locked_unconfirmed_cost_cny": str(locked_cost),
        "total_occupied_cny": str(total_cost),
        "input_tokens": total_input,
        "output_tokens": total_output,
        "terminal_status_counts": _count_map(terminal_statuses),
        "finish_reason_counts": _count_map(finish_reasons),
        "served_model_counts": _count_map(served_models),
        "physical_attempt_latency_ms": latency_stats,
        "confirmation_metric_basis": meter_mode,
        "by_arm_stage": by_arm_stage,
        "pilot_prefix": pilot_audit,
        "reconciliation": {
            "summary_cost_matches_ledger": True,
            "summary_tokens_match_ledger": True,
            "summary_arm_metrics_match_ledger": True,
            "manifest_route_counts_match_ledger": True,
            "pilot_artifact_matches_ledger": True,
            "pilot_counted_once_in_confirmation": counted_once,
        },
    }


def _validate_inputs(
    *,
    manifest: Mapping[str, Any],
    pilot: Mapping[str, Any],
    summary: Mapping[str, Any],
    arms: tuple[str, ...],
    expected_cases: int,
    expected_pilot_cases: int,
) -> None:
    if manifest.get("schema") != RUN_MANIFEST_SCHEMA:
        raise ValueError("manifest schema is not p1-05-e45-run-v1")
    if pilot.get("schema") != PILOT_ARTIFACT_SCHEMA:
        raise ValueError("pilot schema is not p1-05-e45-pilot-v1")
    if summary.get("schema") != FORMAL_SUMMARY_SCHEMA:
        raise ValueError("summary schema is not p1-05-e45-summary-v1")
    if summary.get("status") != "SUCCEEDED":
        raise ValueError("formal summary is not SUCCEEDED; refusing provisional publication")
    if pilot.get("status") != "SUCCEEDED" or pilot.get("within_budget") is not True:
        raise ValueError("pilot did not succeed within budget")
    if pilot.get("experiment") != EXPERIMENT or summary.get("experiment") != EXPERIMENT:
        raise ValueError("experiment identifier mismatch")
    if int(summary.get("cases", -1)) != expected_cases:
        raise ValueError(f"formal summary must contain {expected_cases} cases")
    if int(pilot.get("cases", -1)) != expected_pilot_cases:
        raise ValueError(f"pilot artifact must contain {expected_pilot_cases} cases")
    if tuple(summary.get("arms", ())) != arms:
        raise ValueError("summary arms differ from the frozen four-arm order")
    for key in ("build_sha", "scope", "experiment"):
        if manifest.get(key) != summary.get(key):
            raise ValueError(f"manifest and summary disagree on {key}")
    if manifest.get("build_sha") != pilot.get("build_sha"):
        raise ValueError("manifest and pilot disagree on build_sha")
    if not isinstance(pilot.get("scope"), str) or not pilot["scope"]:
        raise ValueError("pilot scope must be a non-empty string")
    if summary.get("model") != manifest.get("generation"):
        raise ValueError("summary model differs from manifest generation")
    if summary.get("selector") != manifest.get("selector"):
        raise ValueError("summary selector differs from manifest selector")
    if summary.get("bootstrap") != manifest.get("bootstrap"):
        raise ValueError("summary bootstrap differs from manifest")
    if summary.get("cost", {}).get("reconciliation_matches") is not True:
        raise ValueError("runner summary did not confirm cost reconciliation")
    summary_pilot = summary.get("pilot")
    if not isinstance(summary_pilot, Mapping):
        raise ValueError("summary is missing its pilot projection")
    for key in ("cost_cny", "paid_api_calls", "cases", "pilot_mode"):
        if summary_pilot.get(key) != pilot.get(key):
            raise ValueError(f"summary pilot projection disagrees on {key}")


def publish_p1_05_evidence(
    *,
    run_dir: Path,
    evidence_dir: Path = DEFAULT_EVIDENCE_DIR,
    expected_cases: int = EXPECTED_CASES,
    expected_pilot_cases: int = EXPECTED_PILOT_CASES,
) -> dict[str, Any]:
    """Validate a completed run and publish sanitized derived evidence."""

    from benchmarks.experiments.e4_rag_e2e.p1_05_run import (
        render_pareto_svg,
    )

    run_dir = Path(run_dir)
    evidence_dir = Path(evidence_dir)
    manifest_path = run_dir / "manifest.json"
    pilot_path = run_dir / "pilot.json"
    ledger_path = run_dir / "ledger.jsonl"
    summary_path = run_dir / "summary.json"
    for path in (manifest_path, pilot_path, ledger_path, summary_path):
        if not path.is_file():
            raise FileNotFoundError(f"required completed-run artifact is missing: {path}")

    manifest = _read_json(manifest_path)
    pilot = _read_json(pilot_path)
    summary = _read_json(summary_path)
    arms = tuple(str(arm) for arm in summary.get("arms", ()))
    if not arms or len(set(arms)) != len(arms):
        raise ValueError("summary arms must be non-empty and unique")
    _validate_inputs(
        manifest=manifest,
        pilot=pilot,
        summary=summary,
        arms=arms,
        expected_cases=expected_cases,
        expected_pilot_cases=expected_pilot_cases,
    )
    ledger_rows = _read_jsonl(ledger_path)
    ledger_audit = _ledger_audit(
        ledger_rows,
        summary=summary,
        manifest=manifest,
        pilot=pilot,
        arms=arms,
    )
    source_hashes = {
        "manifest.json": _sha256_file(manifest_path),
        "pilot.json": _sha256_file(pilot_path),
        "ledger.jsonl": _sha256_file(ledger_path),
        "summary.json": _sha256_file(summary_path),
    }
    publication_policy = {
        "raw_text_included": False,
        "per_trial_scores_included": False,
        "excluded_run_artifacts": list(_EXCLUDED_RUN_ARTIFACTS),
        "ledger_projection": (
            "aggregate accounting and attempt statistics only; no content, "
            "messages, prompts, per-query identifiers or per-call keys"
        ),
    }
    summary_safe = _allowlisted(summary, _SUMMARY_KEYS)
    manifest_safe = _allowlisted(manifest, _MANIFEST_KEYS)
    pilot_safe = _allowlisted(pilot, _PILOT_KEYS)
    formal_payload = {
        "schema": FORMAL_SCHEMA,
        "experiment": EXPERIMENT,
        "status": summary["status"],
        "summary": summary_safe,
        "manifest": manifest_safe,
        "ledger_audit": ledger_audit,
        "source_artifacts_sha256": source_hashes,
        "publication_policy": publication_policy,
    }
    pilot_payload = {
        "schema": PILOT_SCHEMA,
        "experiment": EXPERIMENT,
        "scope": summary["scope"],
        "status": pilot["status"],
        "pilot": pilot_safe,
        "source_artifacts_sha256": {
            key: source_hashes[key]
            for key in ("manifest.json", "pilot.json", "summary.json", "ledger.jsonl")
        },
        "publication_policy": publication_policy,
    }
    _assert_safe_output(formal_payload)
    _assert_safe_output(pilot_payload)

    pareto = summary.get("pareto")
    if not isinstance(pareto, Mapping):
        raise ValueError("summary is missing Pareto data")
    pareto_svg = render_pareto_svg(pareto)
    if "<svg" not in pareto_svg:
        raise ValueError("rendered Pareto artifact is not SVG")

    evidence_dir.mkdir(parents=True, exist_ok=True)
    formal_path = evidence_dir / FORMAL_FILENAME
    pilot_path_out = evidence_dir / PILOT_FILENAME
    pareto_path = evidence_dir / PARETO_FILENAME
    _write_json_atomic(formal_path, formal_payload)
    _write_json_atomic(pilot_path_out, pilot_payload)
    _write_text_atomic(pareto_path, pareto_svg)

    return {
        "schema": "p1-05-e45-evidence-digest-v1",
        "outputs": {
            "formal": str(formal_path),
            "pilot": str(pilot_path_out),
            "pareto_svg": str(pareto_path),
        },
        "sha256": {
            "formal": _sha256_file(formal_path),
            "pilot": _sha256_file(pilot_path_out),
            "pareto_svg": _sha256_file(pareto_path),
        },
        "source_artifacts_sha256": source_hashes,
        "cases": summary["cases"],
        "groups": summary["groups"],
        "status": summary["status"],
        "cost_cny": summary["cost"]["total_occupied_cny"],
        "ledger": {
            "physical_attempts": ledger_audit["physical_attempts"],
            "logical_calls": ledger_audit["logical_calls"],
            "input_tokens": ledger_audit["input_tokens"],
            "output_tokens": ledger_audit["output_tokens"],
            "retries": ledger_audit["retries"],
        },
    }


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    _write_text_atomic(
        path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )


def main(argv: Sequence[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, default=DEFAULT_EVIDENCE_DIR)
    parser.add_argument("--expected-cases", type=int, default=EXPECTED_CASES)
    parser.add_argument(
        "--expected-pilot-cases", type=int, default=EXPECTED_PILOT_CASES
    )
    args = parser.parse_args(argv)
    digest = publish_p1_05_evidence(
        run_dir=args.run_dir,
        evidence_dir=args.evidence_dir,
        expected_cases=args.expected_cases,
        expected_pilot_cases=args.expected_pilot_cases,
    )
    print(json.dumps(digest, ensure_ascii=False, indent=2))
    return digest


if __name__ == "__main__":
    main()
