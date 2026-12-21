"""Runtime owns a locked approval wait even when a caller cancels a linked case."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.event_store import append_run_terminal_event
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_transitions import request_cancel
from packages.approvals.claim_state import (
    UNRESOLVED_ACTIONS,
    cancel_locked_decisions,
    never_claimed,
)
from packages.approvals.models import Approval


async def cancel_locked_wait(
    session: AsyncSession, *, workspace_id: UUID, agent_run: AgentRun, request_id: str
) -> bool:
    """Caller holds the Run lock and commits the result with its own ledger."""
    if agent_run.workspace_id != workspace_id or agent_run.status != "WAITING_APPROVAL":
        return False
    approvals = list(
        await session.scalars(
            select(Approval)
            .where(Approval.workspace_id == workspace_id, Approval.run_id == agent_run.id)
            .order_by(Approval.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if agent_run.waiting_approval_id not in {row.id for row in approvals} or any(
        row.workspace_id != workspace_id
        or row.run_id != agent_run.id
        or row.requested_by != agent_run.created_by
        or row.agent_version_id != agent_run.agent_version_id
        for row in approvals
    ):
        return False
    now = datetime.now(UTC)
    # Never infer an action outcome from its approval decision. Preserve both
    # claimed and unknown receipts for reconciliation and retire the resume outbox.
    claimed = any(
        row.execution_status in UNRESOLVED_ACTIONS
        or (
            (row.decision_status == "PENDING" or row.execution_status == "NOT_STARTED")
            and not never_claimed(row)
        )
        for row in approvals
    )
    request_cancel(agent_run, claimed=claimed, force=True, now=now)
    cancel_locked_decisions(approvals, now)
    await append_run_terminal_event(session, agent_run, request_id=request_id)
    await session.flush()
    return True
