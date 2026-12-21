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
from packages.approvals.contracts import compute_logical_action_id
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.contracts import ToolDefinition, ToolEffect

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


def completed_action_matches(run: AgentRun, approval: Approval, checkpoint) -> bool:
    """Only replay an unconsumed action node whose *only* effect already has a receipt."""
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
            or state.get("pending_tool_calls")
            or state.get("pre_observations")
            or state.get("executed_observations")
            or state.get("run_status")
            or state.get("failure_code")
            or state.get("final_output") is not None
        ):
            return False
        (item,) = state["action_calls"]
        call = item["call"]
        definition = state["tool_definitions"][call["name"]]
        round_number = state["model_round_count"]
        if (
            state["proposed_tool_calls"] != [call]
            or type(round_number) is not int
            or round_number < 1
            or type(call["proposal_ordinal"]) is not int
            or call["proposal_ordinal"] != 0
            or call.get("invalid_code") is not None
            or not isinstance(definition, ToolDefinition)
            or definition.effect is not ToolEffect.WRITE
            or definition.identity != call["name"]
            or definition.identity != approval.tool_identity
            or definition.revision_id != approval.tool_revision_id
            or item["approval_id"] != str(approval.id)
            or approval.id != run.waiting_approval_id
            or approval.run_id != run.id
            or approval.workspace_id != run.workspace_id
            or approval.agent_version_id != run.agent_version_id
            or approval.requested_by != run.created_by
            or approval.proposal_round != round_number
            or approval.decision_status != "APPROVED"
            or approval.execution_status != "SUCCEEDED"
            or approval.execution_attempt_count != 1
            or not approval.claimed_at
            or not approval.dispatch_started_at
            or not approval.executed_at
            or not approval.claimed_at <= approval.dispatch_started_at <= approval.executed_at
            or approval.failure_code
            or not isinstance(approval.safe_result, Mapping)
        ):
            return False
        digest = canonical_json_hash(call["arguments"])
        return (
            digest == approval.canonical_args_hash
            and digest == canonical_json_hash(approval.canonical_arguments)
            and approval.idempotency_key == approval.logical_action_id
            and approval.logical_action_id
            == compute_logical_action_id(
                workspace_id=run.workspace_id,
                run_id=run.id,
                tool_revision_id=definition.revision_id,
                canonical_args_hash=digest,
                proposal_ordinal=round_number * 1000,
            )
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


async def completed_anchor(
    probe: PostgresCheckpointProbe, run: AgentRun, approvals: Sequence[Approval]
) -> UUID | None:
    """Probe outside row locks. Reconciliation and resume recheck mutable inputs."""
    if not isinstance(probe, PostgresCheckpointProbe) or run.waiting_approval_id is None:
        return None
    if len(approvals) != 1 or approvals[0].id != run.waiting_approval_id:
        return None
    adapter = probe.adapter
    async with adapter.checkpointer() as saver:
        checkpoint = await saver.aget_tuple(adapter.config_for_run(run.workspace_id, run.id))
    anchor = approvals[0]
    return anchor.id if completed_action_matches(run, anchor, checkpoint) else None
