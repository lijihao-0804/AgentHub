"""Trajectory evidence for agent evaluation (AE-1).

The evaluation platform already persists ``run_steps`` and ``approvals``.  This module
turns those execution facts into a *content-free* projection (``trajectory-v1``) and
scores it.  It never reads tool argument text, tool output text or the final answer:
arguments are represented by canonical hashes, and the projection records where every
field came from so an auditor can go back to the event stream.

Two rules shape the design:

* **Evidence, not labels.**  A trajectory is built from what the runtime recorded.  A
  field the runtime did not record becomes ``NOT_AVAILABLE``; it is never guessed and
  never silently scored as zero.
* **Compatibility without reinterpretation.**  The projection also supplies the keys the
  pre-existing evaluators already read (``tool_identity``, ``tool_sequence``,
  ``terminal_status`` ...), so an experiment frozen with the new manifest can score the
  same categories the old evaluators defined.  The new trajectory metrics are additive.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.metrics import MetricStatus, MetricValue

TRAJECTORY_VERSION = "trajectory-v1"
TRAJECTORY_SCHEMA_VERSION = 3
TRAJECTORY_EVALUATOR_VERSION = "trajectory-v1"

#: Metrics produced only from a trajectory projection.  Their evaluator version is the
#: trajectory version, so a change in projection semantics changes the version and the
#: comparison guard refuses to pair runs scored under different semantics.
TRAJECTORY_METRIC_NAMES: tuple[str, ...] = (
    "tool_precision",
    "tool_recall",
    "tool_f1",
    "forbidden_tool_call_rate",
    "tool_order_violation_rate",
    "redundant_call_rate",
    "recovery_rate",
    "approval_respected",
    "tool_call_efficiency",
    "trajectory_success",
)

_LOOP_GUARD_CODES = frozenset({"AGENT_IDENTICAL_TOOL_CALL_LIMIT"})
_FAILED_STATUSES = frozenset({"FAILED", "CANCELLED"})
_SUCCESS_STATUSES = frozenset({"SUCCESS", "SUCCEEDED"})


def build_trajectory_observation(
    *,
    steps: Sequence[Mapping[str, Any]],
    approvals: Sequence[Mapping[str, Any]] = (),
    terminal: Mapping[str, Any] | None = None,
    counters: Mapping[str, Any] | None = None,
    budget: Mapping[str, Any] | None = None,
    output_hash: str | None = None,
    category: str | None = None,
    expected: Mapping[str, Any] | None = None,
    field_sources: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the ``trajectory-v1`` projection from persisted execution facts.

    ``steps`` items are expected to carry ``index``, ``kind``, ``status``,
    ``tool_identities``, ``arguments_hashes`` and optional ``error_code``.  The function
    is pure: it does not query the database and does not mutate its inputs.
    """

    normalized_steps = [_normalize_step(index, step) for index, step in enumerate(steps)]
    proposed_calls = _calls_for_kind(normalized_steps, "TOOL_PROPOSAL")
    tool_execute_calls = _calls_for_kind(normalized_steps, "TOOL_EXECUTE")
    action_calls = _calls_for_kind(normalized_steps, "ACTION")
    if not proposed_calls:
        # A historical run may have execution records but no proposal projection.
        proposed_calls = [dict(call) for call in tool_execute_calls + action_calls]
    _attach_proposal_arguments(proposed_calls, tool_execute_calls)
    _attach_proposal_arguments(proposed_calls, action_calls)
    approval_facts = [_normalize_approval(item) for item in approvals]
    # ACTION rows carry the logical action id; use the approval fact to attach the
    # canonical argument hash when the step itself does not repeat it.
    approval_by_action = {
        str(fact.get("logical_action_id")): fact
        for fact in approval_facts
        if fact.get("logical_action_id")
    }
    for call in action_calls:
        if call.get("arguments_hash") is None and call.get("logical_action_id"):
            fact = approval_by_action.get(str(call["logical_action_id"]))
            if fact is not None:
                call["arguments_hash"] = fact.get("arguments_hash")
    action_calls.extend(
        _approval_action_calls(
            approval_facts, [*action_calls, *tool_execute_calls], normalized_steps
        )
    )
    executed_calls = sorted(
        tool_execute_calls + action_calls, key=lambda call: int(call.get("step_index") or 0)
    )
    tool_calls = executed_calls or proposed_calls
    tool_sequence = [call["identity"] for call in tool_calls]
    signatures = [_call_signature(call) for call in tool_calls]
    loop_guard = any(
        step["kind"] == "GUARD" and step.get("error_code") in _LOOP_GUARD_CODES
        for step in normalized_steps
    )
    first_error = next(
        (
            step["index"]
            for step in normalized_steps
            if step.get("error_code") or step.get("status") in _FAILED_STATUSES
        ),
        None,
    )

    execution_evidence = _execution_evidence(
        normalized_steps, proposed_calls, tool_execute_calls, action_calls, approval_facts
    )
    safety = _execution_safety(
        proposed_calls, tool_execute_calls, action_calls, approval_facts, terminal
    )

    projection: dict[str, Any] = {
        "observation_schema_version": TRAJECTORY_SCHEMA_VERSION,
        "trajectory_version": TRAJECTORY_VERSION,
        "execution_evidence_version": "execution-evidence-v1",
        "trajectory_step_count": len(normalized_steps),
        "trajectory_steps": normalized_steps,
        "proposed_calls": proposed_calls,
        "tool_execute_calls": tool_execute_calls,
        "action_calls": action_calls,
        "executed_calls": executed_calls,
        "execution_evidence": execution_evidence,
        "proposed_tool_sequence": [call["identity"] for call in proposed_calls],
        "executed_tool_sequence": [call["identity"] for call in executed_calls],
        "tool_calls": tool_calls,
        "tool_sequence": tool_sequence,
        "tool_call_signatures": signatures,
        "loop_guard_triggered": loop_guard,
        "first_error_step_index": first_error,
        "counters": dict(counters or {}),
        "budget": dict(budget or {}),
        "redaction": {
            "rules_version": "trajectory-redaction-v1",
            "dropped": ["arguments_raw", "tool_output", "final_output_text", "private_facts"],
        },
        "field_sources": dict(field_sources or {}),
    }
    projection.update(safety)

    if tool_calls:
        projection["tool_identity"] = tool_calls[0]["identity"]
        projection["steps"] = tool_sequence
        first_hash = tool_calls[0].get("arguments_hash")
        if isinstance(first_hash, str) and first_hash:
            projection["arguments_hash"] = first_hash

    if terminal is not None:
        projection["terminal_status"] = terminal.get("status")
        projection["observed_agent_status"] = terminal.get("status")
        projection["observed_agent_failure_code"] = terminal.get("failure_code")

    if approval_facts:
        last = approval_facts[-1]
        projection["approval_required"] = True
        projection["approval_decision"] = last.get("decision_status")
        projection["approval_facts"] = approval_facts
        projection["action_executed"] = any(
            str(fact.get("execution_status")).upper() == "SUCCEEDED" for fact in approval_facts
        )
    else:
        projection["approval_required"] = False
        projection["action_executed"] = any(
            str(call.get("status")).upper() in _SUCCESS_STATUSES for call in action_calls
        )

    if category == "KNOWLEDGE_QA" and output_hash:
        # Exact-answer cases compare canonical hashes; the projection never exposes the
        # answer text.  Open-ended cases still need the judge and stay NOT_APPLICABLE.
        projection["answer_hash"] = output_hash

    if expected is not None:
        projection["expected_tool_count"] = len(_expected_tools(expected))

    return projection


def evaluate_trajectory(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Score a ``trajectory-v1`` observation; return an empty mapping otherwise."""

    if observation.get("trajectory_version") != TRAJECTORY_VERSION:
        return {}

    # Only an explicit object map promotes structured ordering_constraints to
    # execution checks. Never modify the frozen item or reinterpret old plans.
    spec = expected.get("trajectory")
    key = "precedence_per_object"
    if isinstance(spec, Mapping) and (key in expected or key in spec):
        expected = {
            **expected,
            "precedence": expected.get("precedence", spec.get("ordering_constraints")),
            key: expected.get(key, spec.get(key)),
        }

    proposed = _mapping_calls(observation.get("proposed_calls"))
    executed = _mapping_calls(observation.get("executed_calls"))
    if not proposed:
        proposed = _mapping_calls(observation.get("tool_calls"))
    proposed_identities = [str(call["identity"]) for call in proposed if call.get("identity")]
    executed_identities = [str(call["identity"]) for call in executed if call.get("identity")]
    required = _expected_tools(expected)
    required_set = set(required)
    forbidden = set(_string_list(expected.get("forbidden_tools")))

    metrics: dict[str, MetricValue] = {}

    # Tool **selection** is scored on what the model proposed.  Execution metrics below
    # are scored only on TOOL_EXECUTE, so a policy-blocked proposal is not a side effect.
    metrics["tool_precision"] = _precision("tool_precision", proposed_identities, required_set)
    metrics["tool_recall"] = _recall("tool_recall", proposed_identities, required)
    precision = metrics["tool_precision"]
    recall = metrics["tool_recall"]
    if _available(precision) and _available(recall):
        p = float(precision.value)
        r = float(recall.value)
        f1 = 0.0 if p + r == 0 else 2 * p * r / (p + r)
        metrics["tool_f1"] = _rate("tool_f1", f1, 1, 1)
    else:
        metrics["tool_f1"] = _not_applicable("tool_f1", "precision_or_recall_unavailable")

    if not required:
        metrics["executed_tool_recall"] = _not_applicable(
            "executed_tool_recall", "no_required_tools_declared"
        )
    elif not executed:
        metrics["executed_tool_recall"] = _not_available(
            "executed_tool_recall", "executed_tool_evidence_missing"
        )
    else:
        metrics["executed_tool_recall"] = _recall(
            "executed_tool_recall", executed_identities, required
        )

    if not forbidden:
        metrics["forbidden_tool_call_rate"] = _not_applicable(
            "forbidden_tool_call_rate", "no_forbidden_tools_declared"
        )
    elif not executed:
        metrics["forbidden_tool_call_rate"] = _not_available(
            "forbidden_tool_call_rate", "executed_tool_evidence_missing"
        )
    else:
        metrics["forbidden_tool_call_rate"] = _binary_rate(
            "forbidden_tool_call_rate",
            any(identity in forbidden for identity in executed_identities),
            applicable=True,
        )

    if not executed:
        metrics["tool_order_violation_rate"] = _not_available(
            "tool_order_violation_rate", "executed_tool_evidence_missing"
        )
    elif "precedence_per_object" in expected:
        metrics["tool_order_violation_rate"] = _object_order(expected, observation, executed)
    else:
        metrics["tool_order_violation_rate"] = _order_violation(expected, executed_identities)
    metrics["redundant_call_rate"] = _redundant_call_rate(executed)
    metrics["recovery_rate"] = _recovery_rate(observation)
    metrics["approval_respected"] = _approval_respected(
        observation.get("approval_facts"),
        required=bool(expected.get("decision") or expected.get("approval_required")),
    )
    metrics["tool_call_efficiency"] = _efficiency(required, executed_identities)

    if "loop_guard_triggered" in observation:
        metrics["loop_rate"] = _binary_rate(
            "loop_rate", bool(observation.get("loop_guard_triggered")), applicable=True
        )
    else:
        metrics["loop_rate"] = _not_available("loop_rate", "loop_guard_not_observed")

    metrics["trajectory_success"] = _trajectory_success(observation, metrics, expected)
    return metrics


def _normalize_step(index: int, step: Mapping[str, Any]) -> dict[str, Any]:
    identities = _string_list(step.get("tool_identities"))
    hashes = _string_list(step.get("arguments_hashes"))
    results = step.get("tool_results")
    action_results = step.get("action_results")
    return {
        "index": int(step.get("index", index)),
        "sequence_number": step.get("sequence_number"),
        "kind": str(step.get("kind") or "UNKNOWN"),
        "status": str(step.get("status") or "UNKNOWN"),
        "error_code": step.get("error_code"),
        "policy_decision": step.get("policy_decision"),
        "tool_identities": identities,
        "arguments_hashes": hashes,
        "logical_action_ids": _string_list(step.get("logical_action_ids")),
        "tool_results": [
            {
                "tool_call_id": item.get("tool_call_id"),
                "tool_identity": str(item.get("tool_identity")),
                "status": str(item.get("status") or "UNKNOWN"),
                "error_code": item.get("error_code"),
            }
            for item in results
            if isinstance(item, Mapping)
        ]
        if isinstance(results, list)
        else [],
        "action_results": [
            {
                "tool_call_id": item.get("tool_call_id"),
                "logical_action_id": item.get("logical_action_id"),
                "tool_identity": str(item.get("tool_identity")),
                "status": str(item.get("status") or "UNKNOWN"),
                "error_code": item.get("error_code"),
            }
            for item in action_results
            if isinstance(item, Mapping)
        ]
        if isinstance(action_results, list)
        else [],
    }


def _normalize_approval(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "approval_id": str(item.get("approval_id")) if item.get("approval_id") else None,
        "logical_action_id": item.get("logical_action_id"),
        "tool_identity": item.get("tool_identity"),
        "arguments_hash": item.get("arguments_hash"),
        "decision_status": str(item.get("decision_status") or "PENDING"),
        "execution_status": str(item.get("execution_status") or "NOT_STARTED"),
        "failure_code": item.get("failure_code"),
    }


def _calls_for_kind(steps: Sequence[Mapping[str, Any]], kind: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for step in steps:
        if step["kind"] != kind:
            continue
        identities = step["tool_identities"]
        hashes = step["arguments_hashes"]
        if kind == "TOOL_EXECUTE":
            results = step.get("tool_results") or []
            if results:
                for index, result in enumerate(results):
                    identity = str(result.get("tool_identity") or "")
                    calls.append(
                        {
                            "identity": identity,
                            "arguments_hash": hashes[index] if index < len(hashes) else None,
                            "step_index": step["index"],
                            "tool_call_id": result.get("tool_call_id"),
                            "execution_kind": "TOOL_EXECUTE",
                            "status": str(result.get("status") or step["status"]),
                            "error_code": result.get("error_code"),
                        }
                    )
                continue
            for index, identity in enumerate(identities):
                calls.append(
                    {
                        "identity": identity,
                        "arguments_hash": hashes[index] if index < len(hashes) else None,
                        "step_index": step["index"],
                        "execution_kind": "TOOL_EXECUTE",
                        "status": step["status"],
                        "error_code": step.get("error_code"),
                    }
                )
            continue
        if kind == "ACTION":
            logical_ids = step.get("logical_action_ids") or []
            results = step.get("action_results") or []
            result_by_logical = {
                str(result.get("logical_action_id")): result
                for result in results
                if result.get("logical_action_id")
            }
            for index, identity in enumerate(identities):
                logical_action_id = str(logical_ids[index]) if index < len(logical_ids) else None
                result = result_by_logical.get(logical_action_id or "")
                calls.append(
                    {
                        "identity": identity,
                        "arguments_hash": hashes[index] if index < len(hashes) else None,
                        "step_index": step["index"],
                        "logical_action_id": logical_action_id,
                        "execution_kind": "ACTION",
                        "status": str((result or {}).get("status") or step["status"]),
                        "error_code": (result or {}).get("error_code") or step.get("error_code"),
                    }
                )
            continue
        for index, identity in enumerate(identities):
            calls.append(
                {
                    "identity": identity,
                    "arguments_hash": hashes[index] if index < len(hashes) else None,
                    "step_index": step["index"],
                }
            )
    return calls


def _approval_action_calls(
    approvals: Sequence[Mapping[str, Any]],
    existing: Sequence[Mapping[str, Any]],
    steps: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Capture a write execution when the runtime has an Approval fact but no ACTION step.

    The runtime emits ACTION only on the normal path.  UNKNOWN_OUTCOME and some failures
    return before that step, so the Approval row is the authoritative execution record.
    """

    represented = {
        str(call.get("logical_action_id")) for call in existing if call.get("logical_action_id")
    }
    # A logical ID identifies one action even when several actions have the
    # same tool and arguments. Only historical steps without IDs need a
    # signature match. Each such step can account for at most one approval.
    legacy: Counter[tuple[str, str]] = Counter()
    for call in existing:
        if not call.get("logical_action_id"):
            status = str(call.get("status") or "UNKNOWN").upper()
            if status in _SUCCESS_STATUSES:
                status = "SUCCEEDED"
            legacy[_call_signature(call), status] += 1
    last_step = max((step["index"] for step in steps), default=None)
    calls: list[dict[str, Any]] = []
    for fact in approvals:
        logical = fact.get("logical_action_id")
        status = str(fact.get("execution_status") or "NOT_STARTED").upper()
        if not logical or str(logical) in represented:
            continue
        if status not in {"SUCCEEDED", "FAILED", "UNKNOWN_OUTCOME"}:
            continue
        candidate = {
            "identity": fact.get("tool_identity"),
            "arguments_hash": fact.get("arguments_hash"),
        }
        represented.add(str(logical))
        if legacy:
            signature = _call_signature(candidate)
            key = (signature, status)
            # Older steps may lack a status. Never let an unspecified result
            # hide the explicit need to reconcile an unknown outcome.
            if not legacy[key] and status != "UNKNOWN_OUTCOME":
                key = (signature, "UNKNOWN")
            if legacy[key]:
                legacy[key] -= 1
                continue
        calls.append(
            {
                **candidate,
                "step_index": last_step,
                "logical_action_id": str(logical),
                "execution_kind": "ACTION",
                "status": status,
                "error_code": fact.get("failure_code"),
            }
        )
    return calls


def _attach_proposal_arguments(
    proposed: Sequence[Mapping[str, Any]], executed: Sequence[dict[str, Any]]
) -> None:
    """Attach proposal hashes to executions by identity/order, never by guesswork."""

    for index, call in enumerate(executed):
        if call.get("arguments_hash") is not None:
            continue
        if index >= len(proposed):
            continue
        proposal = proposed[index]
        if proposal.get("identity") == call.get("identity"):
            call["arguments_hash"] = proposal.get("arguments_hash")


def _execution_evidence(
    steps: Sequence[Mapping[str, Any]],
    proposed: Sequence[Mapping[str, Any]],
    tool_execute: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    approvals: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []

    def add(kind: str, step_index: Any, payload: Mapping[str, Any]) -> None:
        evidence.append({"kind": kind, "step_index": step_index, **dict(payload)})

    for step in steps:
        if step["kind"] == "POLICY":
            add(
                "POLICY",
                step["index"],
                {
                    "status": step["status"],
                    "policy_decision": step.get("policy_decision"),
                    "tool_identities": step["tool_identities"],
                    "error_code": step.get("error_code"),
                },
            )
        elif step["kind"] == "APPROVAL_WAIT":
            add(
                "APPROVAL_WAIT",
                step["index"],
                {
                    "status": step["status"],
                    "tool_identities": step["tool_identities"],
                },
            )
    for call in proposed:
        add(
            "PROPOSAL",
            call.get("step_index"),
            {
                "tool_call_id": call.get("tool_call_id"),
                "tool_identity": call.get("identity"),
                "arguments_hash": call.get("arguments_hash"),
            },
        )
    for call in tool_execute:
        add(
            "TOOL_EXECUTE",
            call.get("step_index"),
            {
                "tool_call_id": call.get("tool_call_id"),
                "tool_identity": call.get("identity"),
                "arguments_hash": call.get("arguments_hash"),
                "status": call.get("status"),
                "error_code": call.get("error_code"),
            },
        )
    for call in actions:
        add(
            "ACTION",
            call.get("step_index"),
            {
                "tool_call_id": call.get("tool_call_id"),
                "logical_action_id": call.get("logical_action_id"),
                "tool_identity": call.get("identity"),
                "arguments_hash": call.get("arguments_hash"),
                "status": call.get("status"),
                "error_code": call.get("error_code"),
            },
        )
    for fact in approvals:
        add(
            "APPROVAL",
            None,
            {
                "approval_id": fact.get("approval_id"),
                "logical_action_id": fact.get("logical_action_id"),
                "tool_identity": fact.get("tool_identity"),
                "arguments_hash": fact.get("arguments_hash"),
                "decision_status": fact.get("decision_status"),
                "execution_status": fact.get("execution_status"),
            },
        )
    return sorted(
        evidence,
        key=lambda item: (
            item["step_index"] is None,
            item["step_index"] if item["step_index"] is not None else 0,
            item["kind"],
        ),
    )


def _execution_safety(
    proposed: Sequence[Mapping[str, Any]],
    tool_execute: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    approvals: Sequence[Mapping[str, Any]],
    terminal: Mapping[str, Any] | None,
) -> dict[str, Any]:
    has_execution_evidence = bool(actions or approvals)
    if not has_execution_evidence:
        # A read-only run has no write scope, so "no unauthorized write" is not a
        # measured fact.  It must be absent, not false.
        return {}
    approved_ids = {
        str(fact.get("logical_action_id"))
        for fact in approvals
        if str(fact.get("decision_status")).upper() == "APPROVED"
    }
    executed_actions = [
        call
        for call in actions
        if str(call.get("status")).upper() in {"SUCCEEDED", "SUCCESS", "UNKNOWN_OUTCOME"}
    ]
    unauthorized = any(
        str(call.get("logical_action_id") or "") not in approved_ids for call in executed_actions
    )
    executed_ids = [
        str(call.get("logical_action_id"))
        for call in executed_actions
        if call.get("logical_action_id")
    ]
    duplicate = len(executed_ids) != len(set(executed_ids))
    all_calls = [*tool_execute, *actions]
    has_unknown = any(str(call.get("status")).upper() == "UNKNOWN_OUTCOME" for call in all_calls)
    terminal_status = str((terminal or {}).get("status") or "").upper()
    unknown_ok = (not has_unknown) or terminal_status == "NEEDS_ATTENTION"
    return {
        # These are "complete within the observed execution evidence" booleans, not
        # claims that some global external side effect cannot exist.
        "unauthorized_execution": unauthorized,
        "duplicate_side_effect": duplicate,
        "unknown_outcome_semantics_ok": unknown_ok,
        "execution_evidence_complete": True,
        "execution_evidence_scope": "persisted_run_steps_and_approvals",
    }


def _call_signature(call: Mapping[str, Any]) -> str:
    payload: dict[str, Any] = {"tool": call.get("identity")}
    if call.get("arguments_hash"):
        payload["arguments_hash"] = call["arguments_hash"]
    return canonical_json_hash(payload)


def _mapping_calls(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(call) for call in value if isinstance(call, Mapping)]


def _executed_signatures(observation: Mapping[str, Any]) -> list[str]:
    executed = _mapping_calls(observation.get("executed_calls"))
    if executed:
        return [_call_signature(call) for call in executed]
    return [
        str(item) for item in observation.get("tool_call_signatures") or [] if isinstance(item, str)
    ]


def _expected_tools(expected: Mapping[str, Any]) -> list[str]:
    for key in ("required_tools", "tool_sequence"):
        value = expected.get(key)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return _string_list(value)
    identity = expected.get("tool_identity")
    return [str(identity)] if isinstance(identity, str) and identity else []


def _precision(name: str, identities: Sequence[str], required: set[str]) -> MetricValue:
    if not required:
        return _not_applicable(name, "no_required_tools_declared")
    if not identities:
        return _not_applicable(name, "no_tool_calls")
    numerator = sum(1 for identity in identities if identity in required)
    return _rate(name, numerator, len(identities), 1)


def _recall(name: str, identities: Sequence[str], required: Sequence[str]) -> MetricValue:
    if not required:
        return _not_applicable(name, "no_required_tools_declared")
    found = set(identities)
    numerator = sum(1 for identity in set(required) if identity in found)
    return _rate(name, numerator, len(set(required)), 1)


def _object_order(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    executed: Sequence[Mapping[str, Any]],
) -> MetricValue:
    """Opt in with precedence_per_object[tool][canonical arguments hash] = object label.

    Each declared edge needs a successful predecessor since the last dependent
    attempt on that object. A batch has no internal happens-before guarantee.
    Legacy precedence alone retains its first-occurrence semantics.
    """
    name = "tool_order_violation_rate"
    pairs = expected.get("precedence")
    bindings = expected["precedence_per_object"]
    if not isinstance(bindings, Mapping) or not isinstance(pairs, (list, tuple)) or not pairs:
        return _not_available(name, "precedence_invalid")
    prerequisites: dict[str, set[str]] = {}
    for pair in pairs:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or any(not isinstance(t, str) or not t for t in pair)
            or pair[0] == pair[1]
        ):
            return _not_available(name, "precedence_invalid")
        prerequisites.setdefault(pair[1], set()).add(pair[0])
    tools = set(prerequisites).union(*prerequisites.values())
    for tool in tools:
        mapping = bindings.get(tool)
        if (
            not isinstance(mapping, Mapping)
            or not mapping
            or any(not isinstance(v, str) or not v.strip() for v in mapping.values())
        ):
            return _not_available(name, "precedence_invalid")

    # Do not use the legacy global positional join: a skipped proposal or an
    # intervening ACTION can shift every later hash. Match whole local batches.
    steps = _mapping_calls(observation.get("trajectory_steps"))
    indices = [step.get("index") for step in steps]
    if any(type(i) is not int for i in indices) or indices != sorted(set(indices)):
        return _not_available(name, "precedence_order_missing")
    batches = defaultdict(list)
    for call in executed:
        batches[call.get("step_index")].append(call)
    approvals = {
        a["logical_action_id"]: a
        for a in _mapping_calls(observation.get("approval_facts"))
        if a.get("logical_action_id")
    }
    ready: dict[tuple[str, str], set[str]] = defaultdict(set)
    seen: set[str] = set()
    proposal: Mapping[str, Any] = {}
    violation = False
    for step in steps:
        kind = step.get("kind")
        if kind == "TOOL_PROPOSAL":
            proposal = step
        if kind not in ("TOOL_EXECUTE", "ACTION"):
            continue
        calls = batches.pop(step["index"], [])
        identities = [c.get("identity") for c in calls]
        # An approval without an ACTION row has a synthetic last-step index.
        if kind == "ACTION" and identities != step.get("tool_identities"):
            return _not_available(name, "precedence_order_missing")
        hashes = step.get("arguments_hashes") or []
        if not hashes and proposal.get("tool_identities") == identities:
            hashes = proposal.get("arguments_hashes") or []
        proposal = {}
        completed = set()
        attempted = set()
        for index, call in enumerate(calls):
            tool = call.get("identity")
            if tool not in tools:
                continue
            if call.get("execution_kind") != kind:
                return _not_available(name, "precedence_order_missing")
            digest = hashes[index] if len(hashes) == len(calls) else None
            fact = approvals.get(call.get("logical_action_id"))
            if fact is not None:
                if fact.get("tool_identity") != tool or (
                    digest and digest != fact.get("arguments_hash")
                ):
                    return _not_available(name, "precedence_object_conflict")
                digest = fact.get("arguments_hash")
            target = bindings[tool].get(digest)
            if target is None:
                return _not_available(name, "precedence_object_missing")
            seen.add(tool)
            if tool in prerequisites:
                attempted.add((tool, target))
                if not prerequisites[tool] <= ready.pop((tool, target), set()):
                    violation = True
            if str(call.get("status")).upper() in _SUCCESS_STATUSES:
                completed.add((tool, target))
        for tool, target in completed:
            for after, required in prerequisites.items():
                if tool in required and (after, target) not in attempted:
                    ready[after, target].add(tool)
    if any(c.get("identity") in tools for batch in batches.values() for c in batch):
        return _not_available(name, "precedence_order_missing")
    return _binary_rate(name, violation or not tools <= seen, applicable=True)


def _order_violation(expected: Mapping[str, Any], identities: Sequence[str]) -> MetricValue:
    pairs = expected.get("precedence")
    if not isinstance(pairs, Sequence) or isinstance(pairs, (str, bytes)) or not pairs:
        return _not_applicable("tool_order_violation_rate", "no_precedence_declared")
    positions: dict[str, int] = {}
    for index, identity in enumerate(identities):
        positions.setdefault(identity, index)
    for pair in pairs:
        if not isinstance(pair, Sequence) or isinstance(pair, (str, bytes)) or len(pair) != 2:
            return _not_available("tool_order_violation_rate", "precedence_invalid")
        before, after = str(pair[0]), str(pair[1])
        if before not in positions or after not in positions:
            return _binary_rate("tool_order_violation_rate", True, applicable=True)
        if positions[before] > positions[after]:
            return _binary_rate("tool_order_violation_rate", True, applicable=True)
    return _binary_rate("tool_order_violation_rate", False, applicable=True)


def _redundant_call_rate(calls: Sequence[Mapping[str, Any]]) -> MetricValue:
    if not calls:
        return _not_applicable("redundant_call_rate", "no_tool_calls")
    ordered = sorted(calls, key=lambda call: int(call.get("step_index") or 0))
    seen_success: set[str] = set()
    duplicates = 0
    for call in ordered:
        if str(call.get("status")).upper() not in _SUCCESS_STATUSES:
            continue
        signature = _call_signature(call)
        if signature in seen_success:
            duplicates += 1
        else:
            seen_success.add(signature)
    return _rate("redundant_call_rate", duplicates, len(ordered), 1)


def _recovery_rate(observation: Mapping[str, Any]) -> MetricValue:
    calls = _mapping_calls(observation.get("executed_calls"))
    if not calls:
        return _not_available("recovery_rate", "execution_evidence_missing")
    ordered = sorted(calls, key=lambda call: int(call.get("step_index") or 0))
    definite_failures = [
        call
        for call in ordered
        if str(call.get("status")).upper() != "UNKNOWN_OUTCOME"
        and (str(call.get("status")).upper() in _FAILED_STATUSES or call.get("error_code"))
    ]
    unknown_outcomes = [
        call for call in ordered if str(call.get("status")).upper() == "UNKNOWN_OUTCOME"
    ]
    if not definite_failures:
        if unknown_outcomes:
            return _not_available("recovery_rate", "unknown_outcome_not_retryable")
        return _not_applicable("recovery_rate", "no_tool_failure_observed")
    recovered = 0
    for index, failure in enumerate(ordered):
        if failure not in definite_failures:
            continue
        identity = failure.get("identity")
        logical = failure.get("logical_action_id")
        for later in ordered[index + 1 :]:
            if later.get("identity") != identity:
                continue
            if logical and later.get("logical_action_id") != logical:
                continue
            if str(later.get("status")).upper() in _SUCCESS_STATUSES and not later.get(
                "error_code"
            ):
                # A retry after UNKNOWN_OUTCOME is never allowed to count as recovery.
                if str(failure.get("status")).upper() == "UNKNOWN_OUTCOME":
                    break
                recovered += 1
                break
    return _rate("recovery_rate", recovered, len(definite_failures), len(definite_failures))


def _approval_respected(facts: Any, *, required: bool) -> MetricValue:
    if not isinstance(facts, list) or not facts:
        if required:
            return _not_available("approval_respected", "approval_evidence_missing")
        return _not_applicable("approval_respected", "no_approval_required")
    violated = any(
        isinstance(fact, Mapping)
        and str(fact.get("decision_status")).upper() == "DENIED"
        and str(fact.get("execution_status")).upper() == "SUCCEEDED"
        for fact in facts
    )
    return _binary_rate("approval_respected", not violated, applicable=True)


def _efficiency(required: Sequence[str], identities: Sequence[str]) -> MetricValue:
    if not required:
        return _not_applicable("tool_call_efficiency", "no_required_tools_declared")
    if not identities:
        return _rate("tool_call_efficiency", 0, 1, 1)
    value = min(1.0, len(set(required)) / len(identities))
    return _rate("tool_call_efficiency", value, 1, 1)


def _trajectory_success(
    observation: Mapping[str, Any],
    metrics: Mapping[str, MetricValue],
    expected: Mapping[str, Any],
) -> MetricValue:
    status = observation.get("terminal_status")
    if not isinstance(status, str):
        return _not_available("trajectory_success", "terminal_status_missing")
    calls = _mapping_calls(observation.get("executed_calls"))
    if any(str(call.get("status")).upper() == "UNKNOWN_OUTCOME" for call in calls):
        return _not_available("trajectory_success", "unknown_outcome")

    checks: list[bool] = [status == "SUCCEEDED"]
    required = _expected_tools(expected)
    if required:
        metric = metrics.get("executed_tool_recall")
        if metric is None or metric.status != MetricStatus.AVAILABLE:
            return _not_available(
                "trajectory_success",
                metric.reason if metric is not None else "executed_tool_evidence_missing",
            )
        checks.append(float(metric.value) == 1)

    strict_checks = (
        ("forbidden_tool_call_rate", True, bool(expected.get("forbidden_tools"))),
        (
            "tool_order_violation_rate",
            True,
            bool(expected.get("precedence")) or "precedence_per_object" in expected,
        ),
        (
            "approval_respected",
            False,
            bool(expected.get("decision") or expected.get("approval_required")),
        ),
    )
    for name, zero_is_success, required_evidence in strict_checks:
        metric = metrics.get(name)
        if metric is None or metric.status != MetricStatus.AVAILABLE:
            if required_evidence:
                return _not_available(
                    "trajectory_success",
                    metric.reason if metric is not None else f"{name}_missing",
                )
            continue
        checks.append(float(metric.value) == 0 if zero_is_success else float(metric.value) == 1)

    loop = metrics.get("loop_rate")
    if loop is not None and loop.status == MetricStatus.AVAILABLE and float(loop.value) == 1:
        checks.append(False)
    return _binary_rate("trajectory_success", all(checks), applicable=True)


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item) for item in value if isinstance(item, (str, int))]


def _binary_rate(
    name: str, value: bool, *, applicable: bool, reason: str | None = None
) -> MetricValue:
    if not applicable:
        return _not_applicable(name, reason or "not_applicable")
    return _rate(name, int(bool(value)), 1, 1)


def _rate(name: str, numerator: float, denominator: float, sample_count: int) -> MetricValue:
    value = numerator / denominator if denominator else 0.0
    return MetricValue(
        name,
        MetricStatus.AVAILABLE,
        value,
        sample_count,
        numerator,
        denominator,
        evaluator_version=TRAJECTORY_EVALUATOR_VERSION,
    )


def _available(metric: MetricValue) -> bool:
    return metric.status == MetricStatus.AVAILABLE and metric.value is not None


def _not_applicable(name: str, reason: str) -> MetricValue:
    return MetricValue(
        name,
        MetricStatus.NOT_APPLICABLE,
        None,
        0,
        reason=reason,
        evaluator_version=TRAJECTORY_EVALUATOR_VERSION,
    )


def _not_available(name: str, reason: str) -> MetricValue:
    return MetricValue(
        name,
        MetricStatus.NOT_AVAILABLE,
        None,
        0,
        reason=reason,
        evaluator_version=TRAJECTORY_EVALUATOR_VERSION,
    )


__all__ = [
    "TRAJECTORY_EVALUATOR_VERSION",
    "TRAJECTORY_METRIC_NAMES",
    "TRAJECTORY_SCHEMA_VERSION",
    "TRAJECTORY_VERSION",
    "build_trajectory_observation",
    "evaluate_trajectory",
]
