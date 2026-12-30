"""One durable execution owner per run; lost owners are never blindly replayed."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount
from packages.agent_runtime.run_transitions import (
    has_unknown_delegation,
    mark_terminal,
    owns_execution,
)
from packages.agent_runtime.streaming.event_store import append_run_terminal_event
from packages.approvals.claim_state import (
    RECOVERY_BLOCKERS,
    interrupt_claim,
    never_claimed,
    proves_no_dispatch,
)
from packages.core.errors.exceptions import AgentHubError

LEASE_SECONDS = 180
RENEW_SECONDS = 30
RENEW_RETRY_SECONDS = (0.25, 1.0)


def _lease_seconds() -> int:
    if LEASE_SECONDS != 180:
        return LEASE_SECONDS
    from packages.core.config.settings import get_settings

    return int(get_settings().run_execution_lease_seconds)


def _renew_seconds() -> float:
    if RENEW_SECONDS != 30:
        return float(RENEW_SECONDS)
    from packages.core.config.settings import get_settings

    return float(get_settings().run_execution_lease_renew_seconds)


# Remember whether a persisted pointer was authoritative or belonged to
# the previous round. Neither state permits another graph claimant.
FENCED_APPROVAL_STATES = {
    "APPROVAL_RUNNING_LEASE_EXPIRED": "RUNNING",
    "APPROVAL_WAIT_LEASE_EXPIRED": "WAITING_APPROVAL",
}


def cancelled_before_dispatch(run: AgentRun, approvals) -> bool:
    """The active wait and every sibling must rule out a dispatch under the Run lock."""
    return (
        run.status == "CANCEL_REQUESTED"
        and not run.failure_code
        and not has_unknown_delegation(run)
        and run.waiting_approval_id is not None
        and any(
            a.id == run.waiting_approval_id and a.decision_status == "APPROVED" for a in approvals
        )
        and all(
            a.workspace_id == run.workspace_id
            and a.run_id == run.id
            and a.agent_version_id == run.agent_version_id
            and a.requested_by == run.created_by
            and proves_no_dispatch(a)
            for a in approvals
        )
    )


def fence_approval_recovery(run: AgentRun, approvals) -> bool:
    if (
        run.status not in FENCED_APPROVAL_STATES.values()
        or run.failure_code
        or not approvals
        or any(a.execution_status in RECOVERY_BLOCKERS for a in approvals)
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


def _renew_locked(run: AgentRun, token: str, now: datetime) -> bool:
    if run.status not in {"RUNNING", "WAITING_APPROVAL"}:
        return False
    if not owns_execution(run, token, now):
        return False
    run.execution_lease_expires_at = now + timedelta(seconds=_lease_seconds())
    return True


async def _has_blocking_action(session: AsyncSession, run: AgentRun) -> bool:
    from packages.approvals.models import Approval

    # Claims and completions take the same Run lock first. A committed SUCCEEDED
    # receipt can still be consumed by a checkpoint replay without another send.
    blocker_id = await session.scalar(
        select(Approval.id)
        .where(
            Approval.workspace_id == run.workspace_id,
            Approval.run_id == run.id,
            Approval.execution_status.in_(RECOVERY_BLOCKERS),
        )
        .limit(1)
        .with_for_update()
    )
    return blocker_id is not None


async def _mark_interrupted(
    session: AsyncSession, run: AgentRun, failure_code: str, *, original_wait: UUID | None = None
) -> None:
    from packages.approvals.models import Approval

    # Direct recovery callers may already hold a Run lock from session.get().
    state = inspect(run, raiseerr=False)
    if state is not None and state.persistent and "subtask_checkpoints" in state.unloaded:
        await session.refresh(run, ["subtask_checkpoints"])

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
    # An expired resumer which never consumed the wait may only drop its own
    # lease. A replacement owner must still validate the same checkpoint.
    if (
        original_wait is not None
        and run.status == "WAITING_APPROVAL"
        and run.waiting_approval_id == original_wait
        and not run.failure_code
        and not has_unknown_delegation(run)
        and any(a.id == original_wait and never_claimed(a) for a in rows)
        and not any(a.execution_status in RECOVERY_BLOCKERS for a in rows)
    ):
        return
    if (
        failure_code == "RUN_EXECUTION_LEASE_EXPIRED"
        and not has_unknown_delegation(run)
        and fence_approval_recovery(run, rows)
    ):
        # Beat verifies the interrupt after this transaction releases the lock.
        return
    for action in rows:
        if action.execution_status not in RECOVERY_BLOCKERS:
            continue
        interrupt_claim(action)
        failure_code = "ACTION_RECONCILIATION_REQUIRED"
    cancelled = cancelled_before_dispatch(run, rows)
    mark_terminal(
        run,
        "CANCELLED" if cancelled else "NEEDS_ATTENTION",
        None if cancelled else failure_code,
        datetime.now(UTC),
    )
    run.event_log_complete = False
    await append_run_terminal_event(session, run, request_id=f"execution-lease:{run.id}")


async def _release_locked(
    session: AsyncSession,
    run: AgentRun | None,
    token: str,
    reason: str,
    *,
    original_wait: UUID | None = None,
) -> None:
    if run is None or run.execution_owner != token:
        return
    if not owns_execution(run, token, datetime.now(UTC)):
        if run.status in {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"}:
            await _mark_interrupted(
                session, run, "RUN_EXECUTION_LEASE_EXPIRED", original_wait=original_wait
            )
    elif run.status in {"RUNNING", "CANCEL_REQUESTED"}:
        await _mark_interrupted(session, run, reason)
    run.execution_owner = None
    run.execution_lease_expires_at = None


@asynccontextmanager
async def run_execution_lease(
    factory, workspace_id, run_id, *, allowed_statuses, case_id=None, evaluation_actor=None
):
    token = uuid4().hex
    claimed = False
    original_wait = None
    locked_run = (
        select(AgentRun)
        .options(undefer(AgentRun.subtask_checkpoints))
        .where(AgentRun.workspace_id == workspace_id, AgentRun.id == run_id)
        .with_for_update()
    )
    async with factory() as session:
        run = await session.scalar(locked_run)
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
        if run.status in allowed_statuses:
            if run.thread_id is not None or case_id is not None or run.is_evaluation:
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
            # A production queue delivery cannot assume evaluation authority
            # merely by looking up a valid evaluation Run. Check *before*
            # ownership, including recovery of a stale approval interrupt.
            # The actor marker is only a veto. The service also validates
            # the durable experiment binding before invoking the graph.
            if run.is_evaluation and (
                evaluation_actor is None or run.created_by != evaluation_actor
            ):
                raise AgentHubError(
                    "EVALUATION_EXECUTOR_REQUIRED",
                    "This Run requires its evaluation executor.",
                    409,
                )
            now = datetime.now(UTC)
            if run.execution_owner is not None:
                if not owns_execution(run, run.execution_owner, now):
                    await _mark_interrupted(session, run, "RUN_EXECUTION_LEASE_EXPIRED")
                    run.execution_owner = None
                    run.execution_lease_expires_at = None
            elif has_unknown_delegation(run) or await _has_blocking_action(session, run):
                # Fence unresolved sends before starting or resuming the graph.
                await _mark_interrupted(session, run, "UNKNOWN_OUTCOME")
                run.execution_lease_expires_at = None
            else:
                if run.status == "WAITING_APPROVAL":
                    original_wait = run.waiting_approval_id
                run.execution_owner = token
                run.execution_lease_expires_at = datetime.now(UTC) + timedelta(
                    seconds=_lease_seconds()
                )
                claimed = True
        await session.commit()
    if not claimed:
        yield None
        return
    owner_task = asyncio.current_task()
    lost = False
    owned_run = locked_run.where(AgentRun.execution_owner == token)

    async def renew_once() -> str:
        # A pool timeout or transient disconnect is not evidence of lost
        # ownership. Each retry has a fresh transaction and rechecks expiry.
        for delay in (0, *RENEW_RETRY_SECONDS):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with factory() as session:
                    run = await session.scalar(owned_run)
                    now = datetime.now(UTC)
                    if run is None or not owns_execution(run, token, now):
                        return "lost"
                    if run.status == "CANCEL_REQUESTED":
                        # The dispatch guard interrupts cancellable I/O. Do
                        # not tear down an action receipt or its reconciliation.
                        return "stopping"
                    if run.status in {"CANCELLED", "FAILED", "SUCCEEDED", "NEEDS_ATTENTION"}:
                        return "stopping"
                    if not _renew_locked(run, token, now):
                        return "lost"
                    await session.commit()
                    return "renewed"
            except Exception:
                continue
        return "lost"

    async def renew():
        nonlocal lost
        while True:
            await asyncio.sleep(_renew_seconds())
            result = await renew_once()
            if result == "renewed":
                continue
            if result == "stopping":
                return
            lost = True
            try:
                async with factory() as session:
                    run = await session.scalar(owned_run)
                    # A live approval wait stays owned until the graph exits.
                    if run is not None and run.status in {"RUNNING", "CANCEL_REQUESTED"}:
                        await _release_locked(session, run, token, "RUN_EXECUTION_LEASE_LOST")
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
            await _release_locked(
                session, run, token, "RUN_EXECUTION_INTERRUPTED", original_wait=original_wait
            )
            await session.commit()


__all__ = [
    "LEASE_SECONDS",
    "RENEW_SECONDS",
    "run_execution_lease",
]
