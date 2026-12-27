"""Validate pending approval interrupts and already committed writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from packages.agent_runtime.adapters.langgraph import (
    PostgresCheckpointProbe,
    checkpoint_thread_id,
    interrupt_payloads,
)
from packages.agent_runtime.models import AgentRun
from packages.approvals.claim_state import never_claimed
from packages.approvals.contracts import compute_logical_action_id
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.contracts import ToolDefinition, ToolEffect, ToolResult, ToolResultStatus
from packages.tools.policy import ToolPolicy, ToolPolicyDecision

_ACTION = "branch:to:action_execute"
_GLOBAL_TASK = str(UUID(int=0))


def branch_pending(data, node: str) -> bool:
    """LangGraph schedules a branch only for a newer channel version."""
    channel = f"branch:to:{node}"
    version = data["channel_versions"][channel]
    seen = data["versions_seen"].get(node, {}).get(channel)
    return bool(version) and (seen is None or seen < version)


def pending_approval_writes_valid(checkpoint: Any) -> bool:
    """Check the policy task on both reads. The caller checks Approval identity."""
    return pending_approval_payload(checkpoint) is not None


def pending_approval_payload(checkpoint: Any) -> dict[str, Any] | None:
    """Reject mixed node outputs without discarding prior positional resumes."""
    try:
        head = checkpoint.checkpoint
        channels = head["channel_values"]
        if (
            {k for k in channels if k.startswith("branch:to:")} != {"branch:to:policy"}
            or not branch_pending(head, "policy")
            or channels.get("run_status")
            or channels.get("failure_code")
            or channels.get("final_output") is not None
        ):
            return None
        writes = checkpoint.pending_writes
        if not isinstance(writes, (list, tuple)) or not all(
            isinstance(write, (list, tuple)) and len(write) == 3 for write in writes
        ):
            return None
        ((task, _, value),) = [w for w in writes if w[1] == "__interrupt__"]
        if not isinstance(task, str) or not task or task == _GLOBAL_TASK:
            return None
        pending = value if isinstance(value, (list, tuple)) else (value,)
        if len(pending) != 1:
            return None
        (payload,) = interrupt_payloads({"__interrupt__": pending})
        if not payload:
            return None
        slots = {}
        for owner, channel, item in writes:
            # A retried policy can leave its own previous error slot behind.
            if (owner, channel) in slots or not (
                (owner == task and channel in {"__interrupt__", "__resume__", "__error__"})
                or (owner == _GLOBAL_TASK and channel == "__resume__")
            ):
                return None
            slots[owner, channel] = item

        # Both legacy serial waits and partial batches replay the task's list
        # positionally. The global slot mirrors only the most recent command.
        history = slots.get((task, "__resume__"), ())
        if isinstance(history, Mapping):
            history = [history]
        if not isinstance(history, (list, tuple)):
            return None
        seen = set()
        for command in history:
            key = command["approval_id"]
            if (
                not isinstance(key, str)
                or not key
                or key in seen
                or key == payload.get("approval_id")
                or payload.get("approval_id") in command.get("decided_approval_ids", [])
            ):
                return None
            seen.add(key)
        if (_GLOBAL_TASK, "__resume__") in slots and (
            not history or slots[_GLOBAL_TASK, "__resume__"] != history[-1]
        ):
            return None
        return payload
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def frozen_sources_match(run: AgentRun, channels: Mapping[str, Any]) -> bool:
    """A replay must use exactly the ordered sources resolved for this Run.

    Old checkpoints may omit a channel only for Runs with no such binding.
    Never replace a missing snapshot with a fresh resolution of LATEST.
    """
    if not isinstance(channels, Mapping):
        return False
    for field in ("effective_knowledge_snapshots", "effective_wiki_publications"):
        expected = getattr(run, field, None)
        if expected is None:
            expected = []
        actual = channels.get(field, [])
        if (
            not isinstance(expected, list)
            or not isinstance(actual, list)
            or actual != expected
            or not all(isinstance(item, Mapping) for item in actual)
        ):
            return False
    return True


def _receipt_matches(row: Approval, definition: ToolDefinition) -> bool:
    if (
        row.decision_status != "APPROVED"
        or row.execution_status != "SUCCEEDED"
        or type(row.execution_attempt_count) is not int
        or row.execution_attempt_count != 1
        or not row.claimed_at
        or not row.executed_at
        or row.failure_code
        or not isinstance(row.safe_result, Mapping)
    ):
        return False
    if definition.effect is ToolEffect.READ:
        return row.dispatch_started_at is None and row.claimed_at <= row.executed_at
    return (
        definition.effect is ToolEffect.WRITE
        and row.dispatch_started_at is not None
        and row.claimed_at <= row.dispatch_started_at <= row.executed_at
    )


def _round_matches(run, anchor, rows, state, *, preflight: bool) -> bool:
    """Partition proposals by their original ordinal, never by provider call ID."""
    number = state["model_round_count"]
    proposals = state["proposed_tool_calls"]
    actions = state["action_calls"]
    observed = state.get("pre_observations", {})
    if (
        type(number) is not int
        or number < 1
        or anchor.proposal_round != number
        or anchor.id != run.waiting_approval_id
        or not isinstance(proposals, list)
        or not 1 <= len(proposals) <= 1000
        or not isinstance(actions, list)
        or not actions
        or not isinstance(observed, Mapping)
        or len({row.id for row in rows}) != len(rows)
        or len({row.logical_action_id for row in rows}) != len(rows)
    ):
        return False
    current = {}
    for row in rows:
        if (
            row.run_id != run.id
            or row.workspace_id != run.workspace_id
            or row.agent_version_id != run.agent_version_id
            or row.requested_by != run.created_by
            or type(row.proposal_round) is not int
            or not 1 <= row.proposal_round <= number
            or not row.logical_action_id
            or row.idempotency_key != row.logical_action_id
            or canonical_json_hash(row.canonical_arguments) != row.canonical_args_hash
        ):
            return False
        if row.proposal_round == number:
            current[row.logical_action_id] = row
        elif not (
            (row.decision_status in {"DENIED", "EXPIRED"} and never_claimed(row))
            or (
                row.decision_status == "APPROVED"
                and row.execution_status in {"SUCCEEDED", "FAILED"}
            )
        ):
            return False
    if current.get(anchor.logical_action_id) is not anchor:
        return False
    pending, denied, seen_calls, seen_actions = [], set(), set(), set()
    index = 0
    for ordinal, call in enumerate(proposals):
        call_id = call.get("tool_call_id")
        definition = state["tool_definitions"][call["name"]]
        if (
            type(call["proposal_ordinal"]) is not int
            or call["proposal_ordinal"] != ordinal
            or call.get("invalid_code") is not None
            or not isinstance(definition, ToolDefinition)
            or definition.identity != call["name"]
            or not isinstance(call["arguments"], dict)
            or (len(proposals) > 1 and (not isinstance(call_id, str) or not call_id))
            or call_id in seen_calls
        ):
            return False
        seen_calls.add(call_id)
        if ToolPolicy.decide(definition) is ToolPolicyDecision.ALLOW_AUTO:
            pending.append(call)
            continue
        digest = canonical_json_hash(call["arguments"])
        key = compute_logical_action_id(
            workspace_id=run.workspace_id,
            run_id=run.id,
            tool_revision_id=definition.revision_id,
            canonical_args_hash=digest,
            proposal_ordinal=number * 1000 + ordinal,
        )
        row = current.pop(key, None)
        if row is None:
            if not preflight:
                return False
        elif (
            definition.identity != row.tool_identity
            or definition.revision_id != row.tool_revision_id
            or digest != row.canonical_args_hash
        ):
            return False
        if call_id in observed:
            result = observed[call_id]
            if (
                not isinstance(result, ToolResult)
                or result.status is not ToolResultStatus.ERROR
                or result.error_code != "TOOL_APPROVAL_DENIED"
                or result.approval_decision not in {"DENIED", "EXPIRED"}
                or result.approval_execution != "NOT_STARTED"
                or (
                    row is not None
                    and (row.decision_status != result.approval_decision or not never_claimed(row))
                )
            ):
                return False
            denied.add(call_id)
            continue
        item = actions[index]
        index += 1
        identity = item["approval_id"]
        if (
            item["call"] != call
            or canonical_json_hash(item["call"]) != canonical_json_hash(call)
            or str(UUID(identity)) != identity
            or identity in seen_actions
            or (
                row is not None
                and (identity != str(row.id) or not _receipt_matches(row, definition))
            )
            or (row is None and identity == str(anchor.id))
        ):
            return False
        seen_actions.add(identity)
    return (
        not current
        and index == len(actions)
        and denied == set(observed)
        and pending == state.get("pending_tool_calls", [])
        and canonical_json_hash(pending) == canonical_json_hash(state.get("pending_tool_calls", []))
    )


def completed_action_matches(
    run: AgentRun, approval: Approval, checkpoint, *, approvals: Sequence[Approval] | None = None
) -> bool:
    """Validate the anchor on preliminary reads and every receipt on locked reads.

    A WAITING_APPROVAL preflight is not permission to execute. Both the recovery
    probe and the final RUNNING verification must supply the whole locked set
    for a batch. A missing sibling is never a new dispatch opportunity.
    """
    if getattr(checkpoint, "pending_writes", None) not in ([], ()):
        return False
    try:
        config = checkpoint.config["configurable"]
        data = checkpoint.checkpoint
        state = data["channel_values"]
        if (
            not data["id"]
            or config["checkpoint_id"] != data["id"]
            or config["checkpoint_ns"] != ""
            or config["thread_id"] != checkpoint_thread_id(run.workspace_id, run.id)
            or not branch_pending(data, "action_execute")
            or {k for k in state if k.startswith("branch:to:")} != {_ACTION}
            or not frozen_sources_match(run, state)
            or state["run_id"] != str(run.id)
            or state["agent_version_id"] != str(run.agent_version_id)
            or state.get("executed_observations")
            or state.get("run_status")
            or state.get("failure_code")
            or state.get("final_output") is not None
        ):
            return False
        return _round_matches(
            run,
            approval,
            [approval] if approvals is None else approvals,
            state,
            preflight=(
                approvals is None
                and getattr(run, "status", None) == "WAITING_APPROVAL"
                and run.resume_pending
            ),
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


async def completed_anchor(
    probe: PostgresCheckpointProbe, run: AgentRun, approvals: Sequence[Approval]
) -> UUID | None:
    """Probe outside row locks. Reconciliation and resume recheck mutable inputs."""
    if not isinstance(probe, PostgresCheckpointProbe) or run.waiting_approval_id is None:
        return None
    anchor = next((a for a in approvals if a.id == run.waiting_approval_id), None)
    if anchor is None:
        return None
    adapter = probe.adapter
    async with adapter.checkpointer() as saver:
        checkpoint = await saver.aget_tuple(adapter.config_for_run(run.workspace_id, run.id))
    if completed_action_matches(run, anchor, checkpoint, approvals=approvals):
        return anchor.id
    return None
