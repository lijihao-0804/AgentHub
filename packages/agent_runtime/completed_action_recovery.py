"""Recheck a consumed approval checkpoint before continuing its action node."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.frozen import FrozenAgentSpec, parse_frozen_agent_spec
from packages.agent_runtime.history_checkpoint import verify_history_checkpoint_binding
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.approvals.completed_checkpoint import completed_action_matches
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError


@dataclass(frozen=True, slots=True)
class ResumeCheckpoint:
    config: dict[str, Any]
    completed_action: bool


def _checkpoint_value(value):
    # LangGraph's msgpack round trip turns tuples (including fallbacks) into lists.
    if isinstance(value, (tuple, list)):
        return [_checkpoint_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _checkpoint_value(item) for key, item in value.items()}
    return value


def _version_matches(run: AgentRun, version: AgentVersion, action: Approval, state) -> bool:
    try:
        published = version.resolved_spec
        if (
            version.workspace_id != run.workspace_id
            or version.id != run.agent_version_id
            or version.spec_schema_version != published["spec_schema_version"]
            or run.resolved_spec_hash != version.resolved_spec_hash
            or canonical_json_hash(published) != version.resolved_spec_hash
            or not isinstance(state["spec"], FrozenAgentSpec)
        ):
            return False
        spec = parse_frozen_agent_spec(published, workspace_id=run.workspace_id)
        definition = state["tool_definitions"][action.tool_identity]
        (binding,) = [
            tool
            for tool in published["tools"]
            if tool["tool_revision_id"] == str(action.tool_revision_id)
        ]
        return (
            binding["tool_spec_hash"] == definition.spec_hash
            and binding["effect"] == definition.effect
            and _checkpoint_value(asdict(spec)) == _checkpoint_value(asdict(state["spec"]))
            and state["runtime"] == spec.runtime
            and state["effective_knowledge_snapshots"] == (run.effective_knowledge_snapshots or [])
            and state["effective_wiki_publications"] == (run.effective_wiki_publications or [])
        )
    except (AgentHubError, AttributeError, KeyError, TypeError, ValueError):
        return False


async def verify_completed_action(
    factory: async_sessionmaker[AsyncSession],
    run: AgentRun,
    approval: Approval,
    checkpoint: Any,
    owner: str | None,
) -> None:
    """Re-read the receipt under the Run lock after WAITING_APPROVAL was consumed."""
    invalid = AgentHubError(
        "APPROVAL_CHECKPOINT_INVALID", "Cannot verify the completed action checkpoint.", 409
    )
    async with factory() as session:
        current = await session.get(AgentRun, run.id, with_for_update=True)
        if (
            current is None
            or current.workspace_id != run.workspace_id
            or current.agent_version_id != run.agent_version_id
            or current.resolved_spec_hash != run.resolved_spec_hash
            or current.thread_id != run.thread_id
            or current.created_by != run.created_by
            or current.status != "RUNNING"
            or not current.resume_pending
            or not owner
            or current.execution_owner != owner
            or not current.execution_lease_expires_at
            or current.execution_lease_expires_at <= datetime.now(UTC)
        ):
            raise invalid
        actions = list(
            await session.scalars(
                select(Approval)
                .where(Approval.workspace_id == run.workspace_id, Approval.run_id == run.id)
                .order_by(Approval.id)
                .with_for_update()
            )
        )
        matches = [row for row in actions if row.id == approval.id]
        if len(matches) != 1:
            raise invalid
        action = matches[0]
        if (
            action.id != approval.id
            or getattr(checkpoint, "pending_writes", None) is None
            or not completed_action_matches(current, action, checkpoint, approvals=actions)
            or action.logical_action_id != approval.logical_action_id
            or action.claimed_at != approval.claimed_at
            or action.dispatch_started_at != approval.dispatch_started_at
            or action.executed_at != approval.executed_at
            or canonical_json_hash(action.safe_result) != canonical_json_hash(approval.safe_result)
        ):
            raise invalid
        state = checkpoint.checkpoint["channel_values"]
        version = await session.get(AgentVersion, current.agent_version_id)
        if version is None or not all(
            _version_matches(current, version, row, state)
            for row in actions
            if row.proposal_round == action.proposal_round
        ):
            raise invalid
    await verify_history_checkpoint_binding(factory, run=run, state=state)
