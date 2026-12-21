"""Identify the precise post-commit, pre-checkpoint window of an approved write."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from uuid import UUID

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe, checkpoint_thread_id
from packages.agent_runtime.models import AgentRun
from packages.approvals.contracts import compute_logical_action_id
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.contracts import ToolDefinition, ToolEffect

_ACTION = "branch:to:action_execute"


def completed_action_matches(run: AgentRun, approval: Approval, checkpoint) -> bool:
    """Only replay an unconsumed action node whose *only* effect already has a receipt."""
    if getattr(checkpoint, "pending_writes", None) not in ([], ()):
        return False
    try:
        config = checkpoint.config["configurable"]
        data = checkpoint.checkpoint
        state = data["channel_values"]
        version = data["channel_versions"][_ACTION]
        seen = data["versions_seen"].get("action_execute", {}).get(_ACTION)
        if (
            not data["id"]
            or config["checkpoint_id"] != data["id"]
            or config["checkpoint_ns"] != ""
            or config["thread_id"] != checkpoint_thread_id(run.workspace_id, run.id)
            or not version
            or seen == version
            or {k for k in state if k.startswith("branch:to:")} != {_ACTION}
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
