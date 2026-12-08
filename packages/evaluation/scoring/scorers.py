"""Deterministic scorers (V2-3e/f).

Fixed allowlist predicates only (no user Python/SQL). Business postconditions are verified against
an independent environment state snapshot, never the agent's self-report.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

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


def _compare(op: str, actual: Any, expected: Any) -> bool | None:
    """Tri-state assertion: True=PASS, False=FAIL, None=UNKNOWN/missing evidence."""
    if op == "EXISTS":
        return actual is not _MISSING and actual is not None
    if actual is _MISSING:
        # A missing field never satisfies NE/EQ/etc; only an explicit EXISTS can judge it.
        return None
    if op == "EQ":
        return actual == expected
    if op == "NE":
        return actual != expected
    if op == "IN":
        if not isinstance(expected, (list, tuple, set)):
            return None
        return actual in expected
    if op == "CONTAINS":
        if not isinstance(actual, (str, list, tuple, set, Mapping)):
            return None
        try:
            return expected in actual
        except TypeError:
            return None
    if op == "COUNT_EQ":
        try:
            expected_count = int(expected)
        except (TypeError, ValueError):
            return None
        try:
            return len(actual) == expected_count
        except TypeError:
            return None
    if op in {"GT", "GTE", "LT", "LTE"}:
        try:
            left, right = float(actual), float(expected)
        except (TypeError, ValueError):
            return None
        return {
            "GT": left > right,
            "GTE": left >= right,
            "LT": left < right,
            "LTE": left <= right,
        }[op]
    if op == "SCHEMA_VALID":
        if not isinstance(expected, Mapping):
            return None
        try:
            Draft202012Validator.check_schema(expected)
            Draft202012Validator(expected).validate(actual)
        except SchemaError:
            return None
        except ValidationError:
            return False
        return True
    return None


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
        compared = _compare(op, actual, assertion.get("value"))
        status = "UNKNOWN" if compared is None else "PASS" if compared else "FAIL"
        results.append(
            {
                "id": assertion.get("id", index),
                "op": op,
                "ok": compared is True,
                "status": status,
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


def _real_executed_calls(observation: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return unified executed calls from the real trajectory projection.

    ``steps`` is only a list of tool names in the Runtime projection, so it must never
    be parsed as structured call records. The canonical structures are
    ``executed_calls`` / ``tool_execute_calls`` / ``action_calls``.
    """
    for key in ("executed_calls", "tool_execute_calls", "action_calls", "tool_calls"):
        raw = observation.get(key)
        if isinstance(raw, list):
            calls = [dict(item) for item in raw if isinstance(item, Mapping)]
            if calls:
                return calls
    return []


def tool_contract(expected: Mapping[str, Any], observation: Mapping[str, Any]) -> dict[str, Any]:
    from packages.core.canonical.json_hash import canonical_json_hash

    identity = expected.get("tool_identity") or expected.get("tool")
    expected_args = expected.get("arguments")
    if expected_args is None:
        expected_args = expected.get("expected_arguments")
    expected_hash = (
        canonical_json_hash(dict(expected_args)) if isinstance(expected_args, Mapping) else None
    )
    calls = _real_executed_calls(observation)
    if not calls:
        # Legacy/test-only flat observation support; never stitch separate facts.
        legacy_identity = observation.get("executed_identity") or observation.get("tool_identity")
        legacy_status = str(observation.get("execution_status") or "").upper()
        return {
            "tool_selection_ok": (
                identity in {legacy_identity} if identity else legacy_identity is not None
            ),
            "tool_arguments_ok": expected_args is None
            or observation.get("arguments") == expected_args
            or (
                observation.get("arguments_hash") is not None
                and expected_hash is not None
                and str(observation.get("arguments_hash")) == expected_hash
            ),
            "tool_dispatch_observed": bool(observation.get("dispatch_observed"))
            or legacy_identity is not None,
            "tool_execution_succeeded": legacy_status in {"SUCCEEDED", "COMPLETED", "OK"},
        }

    identity_calls = [call for call in calls if not identity or call.get("identity") == identity]
    if expected_hash is not None:
        matching = [
            call
            for call in identity_calls
            if str(call.get("arguments_hash") or "") == expected_hash
        ]
    else:
        matching = identity_calls
    arguments_ok = expected_args is None or bool(matching)
    selected = bool(identity_calls) if identity else bool(calls)
    dispatch_observed = bool(matching) or selected
    success_statuses = {"SUCCEEDED", "SUCCESS", "COMPLETED", "OK"}
    execution_succeeded = bool(matching) and any(
        str(call.get("status") or "").upper() in success_statuses for call in matching
    )
    result = {
        "tool_selection_ok": selected,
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
