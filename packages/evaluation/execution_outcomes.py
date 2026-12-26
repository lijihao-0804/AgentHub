"""Opt-in coverage of required successes in persisted execution records.

Extra calls, safety violations and the final Run status have separate checks.
A later matching success does not establish retry intent or a business effect.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from itertools import groupby
from typing import Any

from packages.evaluation.execution_contract import MANIFEST_KEY, METRIC_NAMES, VERSION
from packages.evaluation.interactive_turns import bound_turns
from packages.evaluation.metrics import MetricStatus, MetricValue
from packages.evaluation.trajectory import (
    TRAJECTORY_SCHEMA_VERSION,
    TRAJECTORY_VERSION,
    build_trajectory_observation,
)

__all__ = [
    "MANIFEST_KEY",
    "METRIC_NAMES",
    "VERSION",
    "evaluate_execution_outcomes",
    "supports_execution_contract",
    "validate_contract",
]

_RECALL, _MET, _SUBSEQUENT = METRIC_NAMES
_EXECUTION_CATEGORIES = ("TOOL", "MULTI_STEP", "INTERACTIVE")
_SUCCESS = {"SUCCESS", "SUCCEEDED"}
_FAILURE = {"FAILED", "ERROR", "CANCELLED"}
_UNKNOWN = "UNKNOWN_OUTCOME"
_DIGEST = re.compile("[0-9a-f]{64}")
_Row = Mapping[str, Any]


def _label(value: Any) -> bool:
    return (
        type(value) is str
        and bool(value.strip())
        and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)
    )


def _target(tool, digest):
    return (
        _label(tool)
        and len(tool) <= 128
        and type(digest) is str
        and _DIGEST.fullmatch(digest) is not None
    )


def supports_execution_contract(category: str, case_input: Mapping[str, Any]) -> bool:
    """Check the selected driver's evidence capability before admitting new work.

    A scripted MULTI_STEP stores turn summaries and proposal names. It has no
    per-Run execution trace binding results to arguments and approvals. Its
    customer reference is also allocated after argument digests are frozen.
    Match the router by key presence, even for an empty or malformed scenario.
    """
    return (
        category in _EXECUTION_CATEGORIES
        and isinstance(case_input, Mapping)
        and not (category == "MULTI_STEP" and "scenario" in case_input)
    )


def validate_contract(raw: Any, *, category: str) -> None:
    if (
        category not in _EXECUTION_CATEGORIES
        or type(raw) is not dict
        or raw.keys() != {"version", "required"}
        or type(raw["version"]) is not str
        or raw["version"] != VERSION
        or type(raw["required"]) is not list
        or not 1 <= len(raw["required"]) <= 32
    ):
        raise ValueError("Invalid execution contract")
    for item in raw["required"]:
        if (
            type(item) is not dict
            or not item.keys() <= {"tool", "arguments_hash", "turn_index"}
            or not _target(item.get("tool"), item.get("arguments_hash"))
            or (
                "turn_index" in item
                and (
                    category != "INTERACTIVE"
                    or type(item["turn_index"]) is not int
                    or not 0 <= item["turn_index"] <= 9
                )
            )
        ):
            raise ValueError("Invalid execution requirement")


def _require(condition):
    if not condition:
        raise ValueError("Incomplete or conflicting execution evidence")


def _same(left, right):
    """JSON equality that cannot turn False into step zero."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(left[k], v) for k, v in right.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _check_views(obs, rebuilt):
    # A proposal, an Approval and a per-call result can all describe ONE execution.
    # Rebuild the redundant views, never sum them or trust a single edited copy.
    _require(obs["trajectory_version"] == TRAJECTORY_VERSION)
    _require(_same(obs["observation_schema_version"], TRAJECTORY_SCHEMA_VERSION))
    _require(obs["execution_evidence_version"] == "execution-evidence-v1")
    for key in (
        "trajectory_step_count",
        "trajectory_steps",
        "proposed_calls",
        "execution_evidence",
        "executed_calls",
        "tool_execute_calls",
        "action_calls",
        "executed_tool_sequence",
        "approval_required",
        "terminal_status",
    ):
        _require(_same(obs[key], rebuilt[key]))
    _require(_same(obs.get("approval_facts", []), rebuilt.get("approval_facts", [])))
    _require(obs.get("execution_evidence_complete", True) is True)
    for key in ("action_executed", "duplicate_side_effect", "unauthorized_execution"):
        _require(_same(obs.get(key), rebuilt.get(key)))
    count = sum(
        len(s["tool_identities"]) for s in obs["trajectory_steps"] if s["kind"] == "TOOL_PROPOSAL"
    )
    for source in (obs["counters"], obs):
        _require(_same(source.get("tool_call_count", count), count))


def _check_run(obs) -> bool:
    """Validate the Run and flag unknown approvals without a physical ACTION step."""
    steps = obs["trajectory_steps"]
    facts = obs.get("approval_facts", [])
    _require(type(steps) is list and steps and type(facts) is list)
    _require(obs["terminal_status"] in {"SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_ATTENTION"})
    rebuilt = build_trajectory_observation(
        steps=steps, approvals=facts, terminal={"status": obs["terminal_status"]}
    )
    _check_views(obs, rebuilt)
    _require(obs.get("observed_agent_status", obs["terminal_status"]) == obs["terminal_status"])
    _require(obs.get("status", obs["terminal_status"]) == obs["terminal_status"])
    _require(facts or not any(s["kind"] == "APPROVAL_WAIT" for s in steps))
    sequence = [s["sequence_number"] for s in steps]
    if any(n is not None for n in sequence):
        _require(all(type(n) is int and n > 0 for n in sequence))
        _require(sequence == sorted(set(sequence)))
    approvals = {}
    ids = set()
    for fact in facts:
        key = fact["logical_action_id"]
        _require(_label(key) and key not in approvals)
        _require(_label(fact["approval_id"]) and fact["approval_id"] not in ids)
        _require(_target(fact["tool_identity"], fact["arguments_hash"]))
        _require(
            fact["decision_status"] in {"APPROVED", "DENIED", "EXPIRED", "CANCELLED", "PENDING"}
        )
        if fact["execution_status"] != "NOT_STARTED":
            _require(fact["decision_status"] == "APPROVED")
            _require(fact["execution_status"] in {"SUCCEEDED", "FAILED", _UNKNOWN})
        approvals[key] = fact
        ids.add(fact["approval_id"])

    # Legacy projections can globally zip unrelated proposal and result lists.
    # Check the actual local batch even when the legacy view supplies a digest.
    proposals = []
    actions = set()
    physical = []
    for index, step in enumerate(steps):
        _require(step["index"] == index)
        kind = step["kind"]
        names, hashes = step["tool_identities"], step["arguments_hashes"]
        if kind == "TOOL_PROPOSAL":
            proposals = list(zip(names, hashes, strict=True))
            _require(all(_target(*pair) for pair in proposals))
        if kind == "FINISH":
            _require(index == len(steps) - 1 and step["status"] == obs["terminal_status"])
        if kind not in {"TOOL_EXECUTE", "ACTION"}:
            _require(not step["tool_results"] and not step["action_results"])
            continue
        write = kind == "ACTION"
        results = step["action_results" if write else "tool_results"]
        _require(not step["tool_results" if write else "action_results"])
        actual = [r["tool_identity"] for r in results]
        _require(not names or names == actual)
        _require(not hashes or len(hashes) == len(results))
        logical_ids = step["logical_action_ids"]
        _require(len(logical_ids) == (len(results) if write else 0))
        if not results:
            _require(not write and not names and not hashes and index > 0)
            _require(
                steps[index - 1]["kind"] == "POLICY" and not steps[index - 1]["tool_identities"]
            )
        candidates = Counter(proposals)
        call_ids = [r["tool_call_id"] for r in results if r["tool_call_id"] is not None]
        _require(
            not call_ids or (all(map(_label, call_ids)) and len(set(call_ids)) == len(results))
        )
        if not write and not hashes and results:
            _require([name for name, _ in proposals] == actual)
            _require(len(set(actual)) == len(set(proposals)))
        for i, result in enumerate(results):
            tool, status = actual[i], result["status"]
            _require(status in _SUCCESS | _FAILURE | {_UNKNOWN})
            _require(result["error_code"] is None or _label(result["error_code"]))
            _require(status not in _SUCCESS or result["error_code"] is None)
            logical = None
            if write:
                logical = result["logical_action_id"]
                _require(logical == logical_ids[i] and logical not in actions)
                fact = approvals[logical]
                _require(fact["tool_identity"] == tool and fact["execution_status"] == status)
                _require(fact["failure_code"] == result["error_code"])
                digest = fact["arguments_hash"]
                actions.add(logical)
            elif hashes:
                digest = hashes[i]
            else:
                # Runtime reads historically persisted arguments on the proposal only.
                digest = proposals[i][1]
            _require(_target(tool, digest) and (not hashes or hashes[i] == digest))
            if proposals:
                _require(candidates[tool, digest] > 0)
                candidates[tool, digest] -= 1
            physical.append((index, kind, tool, digest, logical, status, result["error_code"]))
        proposals = []

    # An interrupted write can leave only an approval. Never promote its synthetic
    # last-step index to a physical success or use it to infer retry chronology.
    for logical, fact in approvals.items():
        if logical not in actions and fact["execution_status"] != "NOT_STARTED":
            _require(fact["execution_status"] == _UNKNOWN)
    calls = obs["executed_calls"]
    recorded = [
        (
            c["step_index"],
            c["execution_kind"],
            c["identity"],
            c["arguments_hash"],
            c.get("logical_action_id"),
            c["status"],
            c.get("error_code"),
        )
        for c in calls
        if c["execution_kind"] != "ACTION" or c.get("logical_action_id") in actions
    ]
    _require(physical == recorded)
    unordered = sum(
        key not in actions and fact["execution_status"] == _UNKNOWN
        for key, fact in approvals.items()
    )
    _require(len(calls) == len(physical) + unordered)
    return unordered > 0


def _check_projection(obs, interactive) -> int | None:
    """Return the first turn whose unknown outcome cannot be placed in time."""
    if not interactive:
        _require(
            not any(
                k in obs
                for k in (
                    "turns",
                    "executed_turn_count",
                    "interactive_evidence",
                    "interactive_driver_version",
                    "interactive_case_id",
                    "terminal_agent_run_id",
                )
            )
        )
        return 0 if _check_run(obs) else None
    from packages.evaluation.interactive_driver import _episode_trajectory

    turns = bound_turns(obs)
    _require(turns and len(turns) <= 10)
    _require(obs["interactive_evidence"]["tool_trace_complete"] is True)
    if obs.get("approval_facts"):
        _require(obs["interactive_evidence"].get("approval_evidence_complete", True) is True)
    _require(obs.get("terminal_agent_run_id", turns[-1]["run_id"]) == turns[-1]["run_id"])
    _require(obs.get("terminal_agent_status", turns[-1]["status"]) == turns[-1]["status"])
    unordered_from = None
    for turn in turns:
        trace = turn["trajectory"]
        if _check_run(trace) and unordered_from is None:
            unordered_from = turn["turn_index"]
        _require(turn["executed_tool_sequence"] == trace["executed_tool_sequence"])
    _check_views(obs, _episode_trajectory(turns))
    return unordered_from


def _matches(required, calls):
    successes = Counter(
        (c["identity"], c["arguments_hash"], c.get("turn_index"))
        for c in calls
        if c["status"] in _SUCCESS
    )
    matched = 0
    free = Counter()
    for item in required:
        pair = item["tool"], item["arguments_hash"]
        if "turn_index" not in item:
            free[pair] += 1
        else:
            key = (*pair, item["turn_index"])
            if successes[key]:
                matched += 1
                successes[key] -= 1
    remaining = Counter()
    for (tool, digest, _), count in successes.items():
        remaining[tool, digest] += count
    return matched + (free & remaining).total()


def _matched_subsequent_successes(calls, unordered_from):
    """Pair each failure at most once with a later batch in the same Run."""
    pending = Counter()
    matched = 0
    for _, group in groupby(calls, key=lambda c: c["step_index"]):
        batch = list(group)
        # An approval-only call can be projected onto FINISH or even a later turn.
        # No success in or after its original Run is provably before the barrier.
        if unordered_from is not None and batch[0].get("turn_index", 0) >= unordered_from:
            break
        if any(c["status"] == _UNKNOWN for c in batch):
            # No ordering within this batch, and no proof that a later call
            # reconciled the outstanding outcome. Keep counting failures.
            break
        current = Counter()
        for call in batch:
            # _check_projection binds each interactive turn to one distinct Run.
            # Non-interactive records come from a single Run and have no turn index.
            key = (
                call.get("turn_index"),
                call["execution_kind"],
                call["identity"],
                call["arguments_hash"],
                call.get("logical_action_id"),
            )
            if call["status"] in _FAILURE:
                current[key] += 1
            elif pending[key]:
                matched += 1
                pending[key] -= 1
        pending.update(current)
    return matched, sum(c["status"] in _FAILURE for c in calls)


def _missing(name, reason, status=MetricStatus.NOT_AVAILABLE):
    return MetricValue(name, status, None, 0, reason=reason, evaluator_version=VERSION)


def _rate(name, numerator, denominator, samples=1):
    return MetricValue(
        name,
        MetricStatus.AVAILABLE,
        numerator / denominator,
        samples,
        numerator,
        denominator,
        evaluator_version=VERSION,
    )


def evaluate_execution_outcomes(
    expected: _Row, observation: _Row, *, category: str | None = None
) -> dict[str, MetricValue]:
    """Bind an explicit dataset category before looking at the observation's own hints."""
    if "execution_contract" not in expected:
        return {}
    contract = expected["execution_contract"]
    try:
        if category is None:
            category = observation.get(
                "category", "INTERACTIVE" if "turns" in observation else "TOOL"
            )
        _require(observation.get("category", category) == category)
        validate_contract(contract, category=category)
        unordered_from = _check_projection(observation, category == "INTERACTIVE")
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return {name: _missing(name, "execution_evidence_unavailable") for name in METRIC_NAMES}
    calls = observation["executed_calls"]
    unknown = any(c["status"] == _UNKNOWN for c in calls)
    if not unknown and (
        observation["terminal_status"] == "NEEDS_ATTENTION"
        or any(t["status"] == "NEEDS_ATTENTION" for t in observation.get("turns", []))
    ):
        return {name: _missing(name, "unknown_outcome_evidence_missing") for name in METRIC_NAMES}
    matched = _matches(contract["required"], calls)
    total = len(contract["required"])
    subsequent, failures = _matched_subsequent_successes(calls, unordered_from)
    return {
        _RECALL: _rate(_RECALL, matched, total),
        _MET: _rate(_MET, int(matched == total and not unknown), 1),
        _SUBSEQUENT: (
            _rate(_SUBSEQUENT, subsequent, failures, failures)
            if failures
            else _missing(_SUBSEQUENT, "unknown_outcome_not_retryable")
            if unknown
            else _missing(_SUBSEQUENT, "no_tool_failure_observed", MetricStatus.NOT_APPLICABLE)
        ),
    }
