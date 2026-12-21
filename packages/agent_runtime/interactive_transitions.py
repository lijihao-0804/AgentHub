"""Conditional Run writes for interactive recovery in the caller's transaction."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.event_store import append_run_terminal_event
from packages.agent_runtime.models import AgentRun

_ACTIVE = frozenset({"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"})
_TERMINAL = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_ATTENTION"})


class InteractiveRunTransitions:
    """Call after locking Runs and checking dispatch and outcome evidence."""

    async def mark_unknown(
        self, session: AsyncSession, *, workspace_id: UUID, run: AgentRun, now: datetime
    ) -> bool:
        """Escalate terminal evidence without replacing an existing failure reason."""
        if run.workspace_id != workspace_id or run.status not in _TERMINAL:
            return False
        if run.execution_owner is not None and (
            run.execution_lease_expires_at is None or run.execution_lease_expires_at > now
        ):
            return False
        # The caller holds the Run lock. Replayed unknown evidence already
        # satisfies record_turn without a second UPDATE or terminal event.
        if run.status == "NEEDS_ATTENTION" and run.failure_code:
            return True
        changed = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id == run.id,
                AgentRun.status == run.status,
                AgentRun.execution_owner == run.execution_owner,
                or_(AgentRun.execution_owner.is_(None), AgentRun.execution_lease_expires_at <= now),
                AgentRun.failure_code == run.failure_code,
            )
            .values(
                status="NEEDS_ATTENTION",
                failure_code=run.failure_code or "INTERACTIVE_UNKNOWN_OUTCOME",
            )
            .returning(AgentRun)
            .execution_options(synchronize_session="fetch", populate_existing=True)
        )
        if changed is None:
            return False
        await append_run_terminal_event(session, changed, request_id=f"interactive:{changed.id}")
        return True

    async def fence_expired(
        self, session: AsyncSession, *, workspace_id: UUID, run: AgentRun, now: datetime
    ) -> bool:
        """A missing lease on an owned active Run is also recovery evidence."""
        if (
            run.workspace_id != workspace_id
            or run.status not in _ACTIVE
            or run.execution_owner is None
            or (run.execution_lease_expires_at is not None and run.execution_lease_expires_at > now)
        ):
            return False
        changed = await session.scalar(
            update(AgentRun)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id == run.id,
                AgentRun.status == run.status,
                AgentRun.execution_owner == run.execution_owner,
                AgentRun.execution_lease_expires_at == run.execution_lease_expires_at,
                AgentRun.failure_code == run.failure_code,
            )
            .values(
                status="NEEDS_ATTENTION",
                failure_code=run.failure_code or "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED",
                execution_owner=None,
                execution_lease_expires_at=None,
                waiting_approval_id=None,
                resume_pending=False,
                completed_at=run.completed_at or now,
            )
            .returning(AgentRun)
            .execution_options(synchronize_session="fetch", populate_existing=True)
        )
        if changed is None:
            return False
        await append_run_terminal_event(session, changed, request_id=f"interactive:{changed.id}")
        return True

    async def cancel_drafts(
        self, session: AsyncSession, *, workspace_id: UUID, run_ids: Sequence[UUID], now: datetime
    ) -> set[UUID]:
        """Only ownerless active drafts with caller-verified safe evidence qualify."""
        if not run_ids:
            return set()
        changed = await session.scalars(
            update(AgentRun)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id.in_(run_ids),
                AgentRun.status.in_(_ACTIVE),
                AgentRun.execution_owner.is_(None),
                # A persisted child attempt contradicts a pre-dispatch draft.
                # Leave it for recovery even if the parent missed its receipt.
                AgentRun.subtask_checkpoints.is_(None),
            )
            .values(
                status="CANCELLED",
                execution_lease_expires_at=None,
                waiting_approval_id=None,
                resume_pending=False,
                completed_at=now,
            )
            .returning(AgentRun)
            .execution_options(synchronize_session="fetch", populate_existing=True)
        )
        cancelled = set()
        for run in changed:
            await append_run_terminal_event(session, run, request_id=f"interactive:{run.id}")
            cancelled.add(run.id)
        return cancelled
