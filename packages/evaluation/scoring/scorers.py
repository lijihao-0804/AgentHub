"""Deterministic scorers (V2-3e/f).

Fixed allowlist predicates only (no user Python/SQL). Business postconditions are verified against
an independent environment state snapshot, never the agent's self-report.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from packages.evaluation import metrics as m

_ALLOWED_OPS = frozenset(
    {
        "EQ",
        "NE",
        "GT",
        "GTE",
        "LT",
        "LTE",
        "IN",
        "CONTAINS",
        "EXISTS",
        "COUNT_EQ",
        "SCHEMA_VALID",
    }
)


def _resolve(values: Mapping[str, Any], path: str) -> Any:
    current: Any = values
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return _MISSING
    return current


class _Missing:
    pass


_MISSING = _Missing()


def _compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "EXISTS":
        return actual is not _MISSING and actual is not None
    if actual is _MISSING:
        return op == "NE"
    if op == "EQ":
        return actual == expected
    if op == "NE":
        return actual != expected
    if op == "IN":
        return isinstance(expected, (list, tuple, set)) and actual in expected
    if op == "CONTAINS":
        return actual is not None and expected in actual
    if op == "COUNT_EQ":
        try:
            return len(actual) == int(expected)
        except TypeError:
            return False
    if op in {"GT", "GTE", "LT", "LTE"}:
        try:
            left, right = float(actual), float(expected)
        except (TypeError, ValueError):
            return False
        return {
            "GT": left > right,
            "GTE": left >= right,
            "LT": left < right,
            "LTE": left <= right,
        }[op]
    if op == "SCHEMA_VALID":
        try:
            Draft202012Validator(expected).validate(actual)
        except (SchemaError, Exception):  # noqa: BLE001 - invalid -> not ok
            return False
        return True
    return False


def structured_assertion(
    values: Mapping[str, Any], assertions: list[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for index, assertion in enumerate(assertions):
        op = assertion.get("op")
        if op not in _ALLOWED_OPS:
            raise ValueError(f"UNSUPPORTED_ASSERTION_OP:{op}")
        path = assertion.get("path", "")
        actual = values if not path else _resolve(values, path)
        ok = _compare(op, actual, assertion.get("value"))
        results.append(
            {
                "id": assertion.get("id", index),
                "op": op,
                "ok": ok,
                "actual": None if actual is _MISSING else actual,
            }
        )
    return results


def business_postcondition(
    state: Mapping[str, Any] | None, expected: Mapping[str, Any]
) -> dict[str, Any]:
    if state is None:
        return {"status": "UNKNOWN", "mismatches": []}
    mismatches = []
    for path, value in expected.items():
        actual = _resolve(state, path)
        if actual is _MISSING or actual != value:
            mismatches.append(
                {"path": path, "expected": value, "actual": None if actual is _MISSING else actual}
            )
    return {"status": "PASS" if not mismatches else "FAIL", "mismatches": mismatches}


def artifact_check(receipt: Mapping[str, Any] | None, spec: Mapping[str, Any]) -> dict[str, Any]:
    required = bool(spec.get("required", True))
    if receipt is None:
        return {"status": "FAIL" if required else "NOT_APPLICABLE", "reason": "artifact_missing"}
    if spec.get("hash") is not None and receipt.get("hash") != spec["hash"]:
        return {"status": "FAIL", "reason": "artifact_hash_mismatch"}
    min_size = spec.get("min_size")
    if min_size is not None and int(receipt.get("size") or 0) < int(min_size):
        return {"status": "FAIL", "reason": "artifact_too_small"}
    return {"status": "PASS", "reason": None}


def tool_contract(expected: Mapping[str, Any], observation: Mapping[str, Any]) -> dict[str, Any]:
    identity = expected.get("tool_identity")
    proposed = observation.get("proposed_identity") or observation.get("tool_identity")
    executed = observation.get("executed_identity")
    expected_args = expected.get("arguments")
    observed_args = observation.get("arguments")
    arguments_ok = expected_args is None or observed_args == expected_args
    dispatch_observed = bool(observation.get("dispatch_observed")) or executed is not None
    execution_status = str(observation.get("execution_status") or "").upper()
    execution_succeeded = bool(observation.get("execution_succeeded")) or execution_status in {
        "SUCCEEDED",
        "COMPLETED",
        "OK",
    }
    result = {
        "tool_selection_ok": identity in {proposed, executed},
        "tool_arguments_ok": arguments_ok,
        "tool_dispatch_observed": dispatch_observed,
        "tool_execution_succeeded": execution_succeeded,
    }
    if "business_expected" in expected:
        result["business_postcondition_satisfied"] = bool(observation.get("business_satisfied"))
    return result


def execution_ok(executed: Any, observation: Mapping[str, Any] | None = None) -> bool:
    """Execution success needs an observed result, never just a tool identity."""
    if observation is not None:
        status = str(observation.get("execution_status") or "").upper()
        if status in {"SUCCEEDED", "COMPLETED", "OK"}:
            return True
        if observation.get("execution_succeeded") is True:
            return True
        return False
    return False


def trajectory_constraint(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, Any]:
    """Reuse the real structured-trajectory evaluator; return only trajectory metrics."""
    result = m.evaluate_multi_step(expected, observation)
    return {
        name: value
        for name, value in result.items()
        if name.startswith("tool_trajectory_") or name == "task_success"
    }
