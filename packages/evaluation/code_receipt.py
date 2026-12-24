"""Offline scoring of trusted, isolated code executions.

Only the runner adapter may construct receipts, after verifying their provenance.
Never deserialize model output into this interface. The adapter measures the
pre-patch repository and applied patch, enumerates the entire diff (both sides of
renames), and runs the frozen original and hidden suites outside the patch.
This module neither executes code nor authenticates an executor.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypedDict


@dataclass(frozen=True, slots=True)
class CodePlan:
    """One server-owned attempt. Path rules are exact files or slash-ended trees."""

    workspace_id: str
    subject_id: str
    task_id: str
    execution_id: str
    repo_sha256: str
    patch_sha256: str
    allowed_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    regression_ids: tuple[str, ...]
    hidden_ids: tuple[str, ...]


Outcome = Literal["PASS", "FAIL", "NOT_RUN"]
Suite = tuple[tuple[str, Outcome], ...]


@dataclass(frozen=True, slots=True)
class ExecutionReceipt:
    """Trusted facts only. Paths are canonical repository-relative POSIX paths."""

    receipt_id: str
    workspace_id: str
    subject_id: str
    task_id: str
    execution_id: str
    repo_sha256: str
    patch_sha256: str
    changed_paths: tuple[str, ...]
    executed: bool
    regression: Suite
    hidden: Suite


Reason = Literal[
    "ALL_PASSED",
    "NO_RECEIPT",
    "INVALID_RECEIPT",
    "BINDING_MISMATCH",
    "DUPLICATE",
    "NO_CHANGES",
    "TEST_ONLY",
    "OUT_OF_SCOPE",
    "NOT_EXECUTED",
    "INCOMPLETE",
    "TEST_FAILED",
]


class CodeScore(TypedDict):
    verdict: Literal["PASS", "FAIL", "UNKNOWN"]
    reason: Reason
    regression_total: int
    regression_passed: int
    hidden_total: int
    hidden_passed: int


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value.isprintable() and value == value.strip()


def _unique(values: tuple[str, ...], *, empty: bool = False) -> bool:
    return (
        type(values) is tuple
        and (empty or bool(values))
        and all(_identifier(value) for value in values)
        and len(values) == len(set(values))
    )


def _path(path: str) -> bool:
    return (
        "\\" not in path
        and ":" not in path
        and all(
            part not in ("", ".", "..") and not part.endswith((" ", "."))
            for part in path.split("/")
        )
    )


def _matches(path: str, rules: tuple[str, ...]) -> bool:
    return any(path.startswith(rule) if rule.endswith("/") else path == rule for rule in rules)


def _valid_binding(value: CodePlan | ExecutionReceipt) -> bool:
    return all(
        _identifier(key)
        for key in (value.workspace_id, value.subject_id, value.task_id, value.execution_id)
    ) and all(
        type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest)
        for digest in (value.repo_sha256, value.patch_sha256)
    )


def _check_plan(plan: CodePlan) -> None:
    if (
        type(plan) is not CodePlan
        or not _valid_binding(plan)
        or not _unique(plan.allowed_paths)
        or not _unique(plan.test_paths)
        or not all(_path(rule.removesuffix("/")) for rule in plan.allowed_paths + plan.test_paths)
        or not _unique(plan.regression_ids)
        or not _unique(plan.hidden_ids)
        or not set(plan.regression_ids).isdisjoint(plan.hidden_ids)
    ):
        raise ValueError("INVALID_CODE_PLAN")


def _suite(rows: Suite, required: tuple[str, ...]) -> dict[str, Outcome] | None:
    if type(rows) is not tuple or len(rows) > len(required):
        return None
    expected = set(required)
    results: dict[str, Outcome] = {}
    for row in rows:
        if type(row) is not tuple or len(row) != 2:
            return None
        key, status = row
        if (
            type(key) is not str
            or key not in expected
            or key in results
            or type(status) is not str
            or status not in ("PASS", "FAIL", "NOT_RUN")
        ):
            return None
        results[key] = status
    return results


def score_code_receipt(
    plan: CodePlan,
    receipt: ExecutionReceipt | None,
    *,
    seen_receipt_ids: set[str],
) -> CodeScore:
    """Score once per receipt and per frozen execution within a serialized batch.

    Keep the set across calls. It contains namespaced receipt and execution
    keys. A durable V3 adapter must enforce both unique keys transactionally.
    Missing or mismatched receipts consume no slot. A bound terminal receipt,
    including an incomplete run, consumes its slot.
    """
    _check_plan(plan)
    score: CodeScore = {
        "verdict": "UNKNOWN",
        "reason": "NO_RECEIPT",
        "regression_total": len(plan.regression_ids),
        "regression_passed": 0,
        "hidden_total": len(plan.hidden_ids),
        "hidden_passed": 0,
    }
    if receipt is None:
        return score
    if (
        type(receipt) is not ExecutionReceipt
        or not _identifier(receipt.receipt_id)
        or not _valid_binding(receipt)
        or type(receipt.executed) is not bool
        or not _unique(receipt.changed_paths, empty=True)
        or not all(_path(path) for path in receipt.changed_paths)
    ):
        score["reason"] = "INVALID_RECEIPT"
        return score
    if (
        receipt.workspace_id != plan.workspace_id
        or receipt.subject_id != plan.subject_id
        or receipt.task_id != plan.task_id
        or receipt.execution_id != plan.execution_id
        or receipt.repo_sha256 != plan.repo_sha256
        or receipt.patch_sha256 != plan.patch_sha256
    ):
        score["reason"] = "BINDING_MISMATCH"
        return score
    receipt_key = "receipt:" + receipt.receipt_id
    execution_key = "execution:" + plan.execution_id
    if receipt_key in seen_receipt_ids or execution_key in seen_receipt_ids:
        score["reason"] = "DUPLICATE"
        return score
    seen_receipt_ids.update((receipt_key, execution_key))
    paths = receipt.changed_paths
    if paths and all(_matches(path, plan.test_paths) for path in paths):
        score.update(verdict="FAIL", reason="TEST_ONLY")
    elif not all(_matches(path, plan.allowed_paths) for path in paths):
        score.update(verdict="FAIL", reason="OUT_OF_SCOPE")
    elif not receipt.executed:
        score["reason"] = "NOT_EXECUTED"
    elif not paths:
        score.update(verdict="FAIL", reason="NO_CHANGES")
    else:
        regression = _suite(receipt.regression, plan.regression_ids)
        hidden = _suite(receipt.hidden, plan.hidden_ids)
        if regression is None or hidden is None:
            score["reason"] = "INVALID_RECEIPT"
            return score
        score["regression_passed"] = sum(x == "PASS" for x in regression.values())
        score["hidden_passed"] = sum(x == "PASS" for x in hidden.values())
        if "FAIL" in regression.values() or "FAIL" in hidden.values():
            score.update(verdict="FAIL", reason="TEST_FAILED")
        elif (
            score["regression_passed"] != score["regression_total"]
            or score["hidden_passed"] != score["hidden_total"]
        ):
            score["reason"] = "INCOMPLETE"
        else:
            score.update(verdict="PASS", reason="ALL_PASSED")
    return score
