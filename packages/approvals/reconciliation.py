"""Small, idempotent reconciliation operations for durable approval state."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.adapters.langgraph import CheckpointProbe
from packages.agent_runtime.event_store import append_approval_wait_event, append_run_terminal_event
from packages.agent_runtime.models import AgentRun
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext

# A RUNNING run that has no pending approval and no checkpoint at all cannot
# be resumed by anything: its worker died before the graph wrote its first
# checkpoint. Once it is also older than this threshold it is migrated to
# NEEDS_ATTENTION instead of being followed forever. The threshold is
# deliberately far above the batch cutoff: a live run virtually always has a
# checkpoint within seconds of starting, so only a genuinely dead run is
# caught, never a slow model call.
RUN_CHECKPOINT_MISSING_AFTER_SECONDS = 900
logger = logging.getLogger(__name__)


class ApprovalReconciliationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        checkpoint_probe: CheckpointProbe | None = None,
        resume_dispatch=None,
    ) -> None:
        self.session_factory = session_factory
        self.checkpoint_probe = checkpoint_probe
        self.resume_dispatch = resume_dispatch

    async def reconcile_run(
        self,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        *,
        checkpoint_exists: bool | None = None,
    ) -> AgentRun:
        if "agent_run" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        if checkpoint_exists is None:
            if self.checkpoint_probe is None:
                raise AgentHubError(
                    "CHECKPOINT_PROBE_NOT_CONFIGURED",
                    "Checkpoint reconciliation is not configured.",
                    503,
                )
            checkpoint_exists = await self.checkpoint_probe.has_checkpoint(
                context.workspace_id, run_id
            )
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .where(AgentRun.workspace_id == UUID(context.workspace_id), AgentRun.id == run_id)
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            if _live_lease(run, datetime.now(UTC)):
                return run
            approvals = list(
                await session.scalars(
                    select(Approval).where(
                        Approval.workspace_id == UUID(context.workspace_id),
                        Approval.run_id == run_id,
                    )
                )
            )
            before_status = run.status
            before_failure_code = run.failure_code
            before_completed_at = run.completed_at
            now = datetime.now(UTC)
            pending, expired_count = _pending_after_expiration(run, approvals, now)
            _apply_reconciliation_transition(
                run,
                pending,
                checkpoint_exists,
                approvals=approvals,
                stale=_run_is_stale(run, now),
            )
            if run.status in {"NEEDS_ATTENTION", "CANCELLED"} and run.completed_at is None:
                run.completed_at = now
            if (before_status, before_failure_code) != (run.status, run.failure_code):
                await _record_run_boundary(session, run, pending, request_id=context.request_id)
            if (
                (before_status, before_failure_code) != (run.status, run.failure_code)
                or before_completed_at != run.completed_at
                or expired_count
                or (run.status == "CANCELLED" and bool(pending))
            ):
                await _append_reconciliation_step(
                    session,
                    run,
                    old_status=before_status,
                    reason=_reconciliation_reason(run, expired_count),
                )
            await session.commit()
            await session.refresh(run)
            return run

    async def reconcile_candidates(
        self,
        *,
        batch_size: int = 100,
        stale_after_seconds: int = 300,
    ) -> dict[str, int]:
        """Reconcile a bounded, tenant-scoped batch for the worker beat task."""

        if self.checkpoint_probe is None:
            raise AgentHubError(
                "CHECKPOINT_PROBE_NOT_CONFIGURED",
                "Checkpoint reconciliation is not configured.",
                503,
            )
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=stale_after_seconds)
        # Reserve ordinary probes for at most one beat interval. An expired
        # execution always bypasses this cursor, even after a failed probe.
        probe_before = now - timedelta(seconds=min(30, max(0, stale_after_seconds)))
        result = {"scanned": 0, "changed": 0, "errors": 0}
        if batch_size <= 0:
            return result
        # Fence lost executions under the original row locks. No checkpoint
        # read (or broker call) is needed to establish loss of ownership.
        async with self.session_factory() as session:
            expired = list(
                await session.scalars(
                    select(AgentRun)
                    .where(
                        AgentRun.status.in_(("RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED")),
                        AgentRun.execution_owner.is_not(None),
                        AgentRun.execution_lease_expires_at <= now,
                    )
                    .order_by(AgentRun.execution_lease_expires_at, AgentRun.id)
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
            )
            expired_ids = [run.id for run in expired]
            result["scanned"] = len(expired)
            for run, run_id in zip(expired, expired_ids, strict=True):
                try:
                    async with session.begin_nested():
                        changed, _ = await _reconcile_locked(session, run, exists=False)
                    result["changed"] += int(changed)
                except Exception:
                    result["errors"] += 1
                    logger.exception(
                        "expired_run_reconciliation_failed", extra={"run_id": str(run_id)}
                    )
            await session.commit()
        remaining = batch_size - len(expired_ids)
        if not remaining:
            return result
        async with self.session_factory() as session:
            candidates = list(
                await session.scalars(
                    select(AgentRun)
                    .where(
                        AgentRun.status.in_(
                            {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED", "NEEDS_ATTENTION"}
                        )
                        | (
                            (AgentRun.status == "CANCELLED")
                            & select(Approval.id)
                            .where(
                                Approval.run_id == AgentRun.id,
                                Approval.workspace_id == AgentRun.workspace_id,
                                Approval.decision_status == "PENDING",
                            )
                            .exists()
                        ),
                        AgentRun.started_at <= cutoff,
                        AgentRun.id.not_in(expired_ids),
                        or_(
                            AgentRun.reconciled_at.is_(None), AgentRun.reconciled_at < probe_before
                        ),
                        or_(
                            AgentRun.execution_lease_expires_at.is_(None),
                            AgentRun.execution_lease_expires_at <= now,
                        ),
                        # Owned, dated executions belong only to the priority scan.
                        or_(
                            AgentRun.execution_owner.is_(None),
                            AgentRun.execution_lease_expires_at.is_(None),
                        ),
                    )
                    .order_by(
                        AgentRun.reconciled_at.asc().nullsfirst(), AgentRun.started_at, AgentRun.id
                    )
                    .limit(remaining)
                    .with_for_update(skip_locked=True)
                )
            )
            # Advance the cursor even when the checkpoint probe itself fails;
            # a permanently broken first page must not starve later runs.
            for candidate in candidates:
                candidate.reconciled_at = datetime.now(UTC)
            await session.commit()
        result["scanned"] += len(candidates)
        for candidate in candidates:
            try:
                exists = await self.checkpoint_probe.has_checkpoint(
                    candidate.workspace_id, candidate.id
                )
                async with self.session_factory() as session:
                    run = await session.scalar(
                        select(AgentRun)
                        .where(
                            AgentRun.workspace_id == candidate.workspace_id,
                            AgentRun.id == candidate.id,
                            AgentRun.reconciled_at == candidate.reconciled_at,
                            AgentRun.status == candidate.status,
                            AgentRun.execution_owner == candidate.execution_owner,
                        )
                        .with_for_update()
                    )
                    if run is None or _live_lease(run, datetime.now(UTC)):
                        continue
                    changed, approvals = await _reconcile_locked(session, run, exists)
                    await session.commit()
                    result["changed"] += int(changed)
                if (
                    self.resume_dispatch is not None
                    and run.status == "WAITING_APPROVAL"
                    and getattr(run, "resume_pending", False)
                ):
                    active = getattr(run, "waiting_approval_id", None)
                    decided = next(
                        (
                            a
                            for a in approvals
                            if a.decision_status != "PENDING" and (active is None or a.id == active)
                        ),
                        None,
                    )
                    if decided is not None:
                        await self.resume_dispatch(run, decided)
            except Exception:
                result["errors"] += 1
                logger.exception(
                    "approval_reconciliation_failed", extra={"run_id": str(candidate.id)}
                )
        return result


def _live_lease(run: AgentRun, now: datetime) -> bool:
    expiry = getattr(run, "execution_lease_expires_at", None)
    return bool(expiry and (expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)) > now)


async def _reconcile_locked(
    session: AsyncSession, run: AgentRun, exists: bool
) -> tuple[bool, list[Approval]]:
    before = (run.status, run.failure_code)
    approvals = list(
        await session.scalars(
            select(Approval).where(
                Approval.workspace_id == run.workspace_id,
                Approval.run_id == run.id,
            )
        )
    )
    before_status = run.status
    before_completed_at = run.completed_at
    now = datetime.now(UTC)
    run.reconciled_at = now
    pending, expired_count = _pending_after_expiration(run, approvals, now)
    _apply_reconciliation_transition(
        run,
        pending,
        exists,
        approvals=approvals,
        stale=_run_is_stale(run, now),
    )
    if run.status in {"NEEDS_ATTENTION", "CANCELLED"} and run.completed_at is None:
        run.completed_at = now
    if before != (run.status, run.failure_code):
        await _record_run_boundary(
            session, run, pending, request_id=f"approval-reconciliation:{run.id}"
        )
    changed = (
        before != (run.status, run.failure_code)
        or before_completed_at != run.completed_at
        or (run.status == "CANCELLED" and bool(pending))
        or expired_count
    )
    if changed:
        await _append_reconciliation_step(
            session,
            run,
            old_status=before_status,
            reason=_reconciliation_reason(run, expired_count),
        )
    return bool(changed), approvals


def _pending_after_expiration(
    run: AgentRun, approvals: list[Approval], now: datetime
) -> tuple[list[Approval], int]:
    pending = []
    expired = 0
    cancelling = run.status in {"CANCELLED", "CANCEL_REQUESTED"}
    for approval in approvals:
        if approval.decision_status != ApprovalDecisionStatus.PENDING:
            continue
        if not cancelling and approval.expires_at is not None and approval.expires_at <= now:
            approval.decision_status = ApprovalDecisionStatus.EXPIRED
            approval.decided_at = now
            expired += 1
        else:
            pending.append(approval)
    return pending, expired


def _apply_reconciliation_transition(
    run: AgentRun,
    pending: list[Approval],
    checkpoint_exists: bool,
    *,
    approvals: list[Approval] | None = None,
    stale: bool = False,
) -> None:
    all_approvals = approvals or pending
    before_status = run.status
    now = datetime.now(UTC)
    if _live_lease(run, now):
        return
    expired_owner = bool(getattr(run, "execution_owner", None))
    if expired_owner:
        run.status = "NEEDS_ATTENTION"
        run.event_log_complete = False
        run.failure_code = "RUN_EXECUTION_LEASE_EXPIRED"
        run.resume_pending = False
        run.execution_owner = None
        run.execution_lease_expires_at = None
    if (stale or expired_owner) and any(a.execution_status == "CLAIMED" for a in all_approvals):
        for approval in all_approvals:
            if approval.execution_status == "CLAIMED":
                approval.execution_status = "UNKNOWN_OUTCOME"
                approval.failure_code = "ACTION_OUTCOME_UNKNOWN"
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
        run.resume_pending = False
        run.event_log_complete = False
        return
    if run.status == "RUNNING" and pending:
        if not checkpoint_exists:
            run.status = "NEEDS_ATTENTION"
            run.failure_code = "APPROVAL_CHECKPOINT_MISSING"
        else:
            run.status = "WAITING_APPROVAL"
    if run.status == "RUNNING" and stale and not checkpoint_exists:
        # No pending approval, no checkpoint, and no progress for longer than
        # the zombie threshold: nothing can resume this run, so it must not
        # stay RUNNING (and keep stream followers polling) forever.
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "RUN_CHECKPOINT_MISSING"
    if run.status == "WAITING_APPROVAL" and not checkpoint_exists:
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "APPROVAL_CHECKPOINT_MISSING"
    if run.status == "CANCEL_REQUESTED" and any(
        approval.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for approval in all_approvals
    ):
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
    elif run.status == "CANCEL_REQUESTED":
        run.status = "CANCELLED"
        run.failure_code = None
    if run.status == "WAITING_APPROVAL" and checkpoint_exists and not pending:
        active = getattr(run, "waiting_approval_id", None)
        if any(
            a.decision_status != "PENDING" and (active is None or a.id == active)
            for a in all_approvals
        ):
            run.resume_pending = True
    if run.status == "CANCELLED":
        run.resume_pending = False
        run.waiting_approval_id = None
        for approval in pending:
            approval.decision_status = ApprovalDecisionStatus.CANCELLED
            approval.decided_at = now
    if run.status != before_status:
        run.event_log_complete = False


def _run_is_stale(run: AgentRun, now: datetime) -> bool:
    if run.started_at is None:
        return False
    started_at = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=UTC)
    return started_at <= now - timedelta(seconds=RUN_CHECKPOINT_MISSING_AFTER_SECONDS)


async def _record_run_boundary(
    session: AsyncSession, run: AgentRun, pending: list[Approval], *, request_id: str
) -> None:
    if run.status == "WAITING_APPROVAL":
        active = [
            approval
            for approval in pending
            if run.waiting_approval_id is None or approval.id == run.waiting_approval_id
        ]
        if len(active) == 1:
            run.waiting_approval_id = active[0].id
            await append_approval_wait_event(session, run, active[0], request_id=request_id)
    else:
        await append_run_terminal_event(session, run, request_id=request_id)


async def _append_reconciliation_step(
    session: AsyncSession,
    run: AgentRun,
    *,
    old_status: str,
    reason: str,
) -> None:
    from packages.agent_runtime.models import RunStep

    sequence = await session.scalar(
        select(RunStep.sequence_number)
        .where(RunStep.workspace_id == run.workspace_id, RunStep.agent_run_id == run.id)
        .order_by(desc(RunStep.sequence_number))
        .limit(1)
    )
    session.add(
        RunStep(
            workspace_id=run.workspace_id,
            agent_run_id=run.id,
            sequence_number=int(sequence or 0) + 1,
            kind="RECONCILIATION",
            status=run.status,
            safe_metadata={
                "reason": reason,
                "old_status": old_status,
                "new_status": run.status,
                "failure_code": run.failure_code,
            },
        )
    )


def _reconciliation_reason(run: AgentRun, expired_count: int) -> str:
    if expired_count:
        return "approval_expired"
    if run.failure_code == "APPROVAL_CHECKPOINT_MISSING":
        return "checkpoint_missing"
    if run.failure_code == "RUN_CHECKPOINT_MISSING":
        return "orphan_running_reconciliation"
    if run.failure_code == "ACTION_RECONCILIATION_REQUIRED":
        return "claimed_action_reconciliation"
    if run.status == "WAITING_APPROVAL":
        return "checkpoint_recovered"
    return "terminal_reconciliation"


__all__ = ["ApprovalReconciliationService"]
