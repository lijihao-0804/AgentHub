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
    from packages.core.canonical.json_hash import canonical_json_hash

    identity = expected.get("tool_identity")
    steps = [step for step in observation.get("steps") or [] if isinstance(step, Mapping)]
    first_tool_identities = [
        str(value)
        for step in steps
        for value in (step.get("tool_identities") or [])
        if value
    ]
    proposed = (
        observation.get("proposed_identity")
        or observation.get("tool_identity")
        or (first_tool_identities[0] if first_tool_identities else None)
    )
    executed = observation.get("executed_identity")
    expected_args = expected.get("arguments")
    if expected_args is None:
        expected_args = expected.get("expected_arguments")
    observed_args = observation.get("arguments")
    observed_hash = observation.get("arguments_hash")
    if observed_hash is None:
        for step in steps:
            hashes = [value for value in (step.get("arguments_hashes") or []) if value]
            if hashes:
                observed_hash = hashes[0]
                break
    if expected_args is None:
        arguments_ok = True
    elif isinstance(observed_args, Mapping):
        arguments_ok = dict(observed_args) == dict(expected_args)
    elif observed_hash is not None:
        arguments_ok = str(observed_hash) == canonical_json_hash(dict(expected_args))
    else:
        arguments_ok = False
    tool_results = [
        result
        for step in steps
        for result in (step.get("tool_results") or [])
        if isinstance(result, Mapping)
    ]
    action_results = [
        result
        for step in steps
        for result in (step.get("action_results") or [])
        if isinstance(result, Mapping)
    ]
    dispatch_observed = (
        bool(observation.get("dispatch_observed"))
        or executed is not None
        or bool(first_tool_identities)
        or any(step.get("arguments_hashes") for step in steps)
    )
    execution_status = str(observation.get("execution_status") or "").upper()
    observed_result_statuses = {
        str(result.get("status") or "").upper() for result in [*tool_results, *action_results]
    }
    execution_succeeded = (
        bool(observation.get("execution_succeeded"))
        or execution_status in {"SUCCEEDED", "COMPLETED", "OK"}
        or bool(observed_result_statuses & {"SUCCEEDED", "COMPLETED", "OK"})
    )
    result = {
        "tool_selection_ok": identity in {proposed, executed} if identity else proposed is None,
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
