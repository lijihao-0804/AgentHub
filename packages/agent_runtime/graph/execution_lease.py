"""One durable execution owner per run; lost owners are never blindly replayed."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount
from packages.agent_runtime.streaming.event_store import append_run_terminal_event
from packages.core.errors.exceptions import AgentHubError

LEASE_SECONDS = 180
RENEW_SECONDS = 30


# Remember whether a persisted pointer was authoritative or belonged to
# the previous round. Neither state permits another graph claimant.
FENCED_APPROVAL_STATES = {
    "APPROVAL_RUNNING_LEASE_EXPIRED": "RUNNING",
    "APPROVAL_WAIT_LEASE_EXPIRED": "WAITING_APPROVAL",
}


def cancelled_before_claim(run: AgentRun, approvals) -> bool:
    """Only infer cancellation for an intact, never-started approval wait."""
    return (
        run.status == "CANCEL_REQUESTED"
        and not run.failure_code
        and any(
            a.id == run.waiting_approval_id and a.decision_status == "APPROVED" for a in approvals
        )
        and all(
            a.decision_status != "PENDING"
            and a.execution_status == "NOT_STARTED"
            and a.execution_attempt_count == 0
            and a.claimed_at is a.dispatch_started_at is a.executed_at is None
            for a in approvals
        )
    )


def fence_approval_recovery(run: AgentRun, approvals) -> bool:
    if (
        run.status not in FENCED_APPROVAL_STATES.values()
        or run.failure_code
        or not approvals
        or any(
            a.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME", "CONFIRMED_NOT_EXECUTED"}
            for a in approvals
        )
    ):
        return False
    run.execution_owner = None
    run.execution_lease_expires_at = None
    run.failure_code = next(k for k, v in FENCED_APPROVAL_STATES.items() if v == run.status)
    run.status = "NEEDS_ATTENTION"
    run.resume_pending = False
    run.reconciled_at = None
    run.event_log_complete = False
    return True


def _live(expiry, now):
    return expiry is not None and (expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)) > now


async def _mark_interrupted(session: AsyncSession, run: AgentRun, failure_code: str) -> None:
    from packages.approvals.models import Approval

    # The next claimant may observe the dead owner before Beat does. Fence
    # unconfirmed writes in the same transaction as releasing ownership.
    actions = await session.scalars(
        select(Approval)
        .where(
            Approval.workspace_id == run.workspace_id,
            Approval.run_id == run.id,
        )
        .with_for_update()
    )
    rows = list(actions)
    if failure_code == "RUN_EXECUTION_LEASE_EXPIRED" and fence_approval_recovery(run, rows):
        # Beat verifies the interrupt after this transaction releases the lock.
        return
    for action in rows:
        if action.execution_status not in {"CLAIMED", "UNKNOWN_OUTCOME", "CONFIRMED_NOT_EXECUTED"}:
            continue
        if action.execution_status == "CLAIMED":
            action.execution_status = "UNKNOWN_OUTCOME"
            action.failure_code = "ACTION_OUTCOME_UNKNOWN"
        failure_code = "ACTION_RECONCILIATION_REQUIRED"
    run.resume_pending = False
    if cancelled_before_claim(run, rows):
        run.status = "CANCELLED"
        run.waiting_approval_id = None
        run.failure_code = None
    else:
        run.status = "NEEDS_ATTENTION"
        run.failure_code = failure_code
    run.event_log_complete = False
    run.completed_at = datetime.now(UTC)
    await append_run_terminal_event(session, run, request_id=f"execution-lease:{run.id}")


@asynccontextmanager
async def run_execution_lease(factory, workspace_id, run_id, *, allowed_statuses, case_id=None):
    token = uuid4().hex
    claimed = False
    async with factory() as session:
        run = await session.scalar(
            select(AgentRun)
            .where(AgentRun.workspace_id == workspace_id, AgentRun.id == run_id)
            .with_for_update()
        )
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
        now = datetime.now(UTC)
        if run.status in allowed_statuses:
            if run.thread_id is not None or case_id is not None:
                linked_case = await session.scalar(
                    select(RunBudgetAccount.case_id).where(
                        RunBudgetAccount.workspace_id == workspace_id,
                        RunBudgetAccount.run_id == run_id,
                    )
                )
                if linked_case != case_id:
                    raise AgentHubError(
                        "RUN_BUDGET_BINDING_UNAVAILABLE",
                        "This Run requires its bound case budget executor.",
                        409,
                    )
            if run.execution_owner:
                if not _live(run.execution_lease_expires_at, now):
                    await _mark_interrupted(session, run, "RUN_EXECUTION_LEASE_EXPIRED")
                    run.execution_owner = None
                    run.execution_lease_expires_at = None
            else:
                run.execution_owner = token
                run.execution_lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
                claimed = True
        await session.commit()
    if not claimed:
        yield None
        return
    owner_task = asyncio.current_task()
    lost = False
    owned_run = (
        select(AgentRun)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.id == run_id,
            AgentRun.execution_owner == token,
        )
        .with_for_update()
    )

    async def renew():
        nonlocal lost
        while True:
            await asyncio.sleep(RENEW_SECONDS)
            try:
                async with factory() as session:
                    result = await session.execute(
                        update(AgentRun)
                        .where(
                            AgentRun.workspace_id == workspace_id,
                            AgentRun.id == run_id,
                            AgentRun.execution_owner == token,
                            AgentRun.execution_lease_expires_at > func.now(),
                        )
                        .values(
                            execution_lease_expires_at=datetime.now(UTC)
                            + timedelta(seconds=LEASE_SECONDS)
                        )
                    )
                    await session.commit()
                    if result.rowcount == 1:
                        continue
            except Exception:
                pass
            lost = True
            try:
                async with factory() as session:
                    run = await session.scalar(owned_run)
                    if run is not None and run.status in {"RUNNING", "CANCEL_REQUESTED"}:
                        await _mark_interrupted(session, run, "RUN_EXECUTION_LEASE_LOST")
                    await session.commit()
            except Exception:
                # Leave the lease in place: the next claimant must fence the
                # expired owner to NEEDS_ATTENTION, never re-execute the graph.
                pass
            owner_task.cancel()
            return

    renewal = asyncio.create_task(renew())
    try:
        yield token
    except asyncio.CancelledError:
        if lost:
            raise AgentHubError(
                "RUN_EXECUTION_LEASE_LOST",
                "Run ownership was lost; reconciliation is required.",
                409,
            ) from None
        raise
    finally:
        renewal.cancel()
        with suppress(asyncio.CancelledError):
            await renewal
        # A newer owner/maintenance transition cannot be cleared by this worker.
        async with factory() as session:
            run = await session.scalar(owned_run)
            if run is not None:
                # Release and nonterminal fencing form one transaction.
                if run.status in {"RUNNING", "CANCEL_REQUESTED"}:
                    await _mark_interrupted(session, run, "RUN_EXECUTION_INTERRUPTED")
                run.execution_owner = None
                run.execution_lease_expires_at = None
            await session.commit()


__all__ = [
    "LEASE_SECONDS",
    "RENEW_SECONDS",
    "run_execution_lease",
]
