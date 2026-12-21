"""Small, idempotent reconciliation operations for durable approval state."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import case, desc, extract, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.adapters.langgraph import (
    CheckpointProbe,
    PostgresCheckpointProbe,
    interrupt_payloads,
)
from packages.agent_runtime.event_store import append_approval_wait_event, append_run_terminal_event
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.run_limits import wall_budget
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


def _due_approval_waits(now: datetime, limit: int):
    # Filter before LIMIT so older unlimited waits cannot starve deadlines.
    # Guard the cast against malformed legacy JSON, including numeric strings.
    value = AgentVersion.resolved_spec["runtime"]["max_wall_seconds"]
    seconds = case(
        (
            (func.jsonb_typeof(value) == "number")
            & value.as_string().regexp_match(r"^[1-9][0-9]{0,4}$"),
            value.as_integer(),
        )
    )
    return (
        select(AgentRun)
        .join(
            AgentVersion,
            (AgentVersion.workspace_id == AgentRun.workspace_id)
            & (AgentVersion.id == AgentRun.agent_version_id),
        )
        .where(
            AgentRun.status == "WAITING_APPROVAL",
            AgentRun.execution_owner.is_(None),
            AgentRun.execution_lease_expires_at.is_(None),
            seconds <= 86400,
            seconds <= extract("epoch", literal(now) - AgentRun.started_at),
        )
        .order_by(AgentRun.started_at, AgentRun.id)
        .limit(limit)
        .with_for_update(of=AgentRun, skip_locked=True)
    )


async def _probe_approval_checkpoint(
    probe: CheckpointProbe, workspace_id: UUID | str, run_id: UUID
) -> tuple[bool, Mapping[str, object] | None]:
    """Read the actual interrupt outside Run locks. Existence alone cannot select a batch."""
    if not isinstance(probe, PostgresCheckpointProbe):
        return await probe.has_checkpoint(workspace_id, run_id), None
    adapter = probe.adapter
    async with adapter.checkpointer() as saver:
        checkpoint = await saver.aget_tuple(adapter.config_for_run(workspace_id, run_id))
    if checkpoint is None:
        return False, None
    pending = []
    for write in checkpoint.pending_writes or ():
        if write[1] == "__interrupt__":
            value = write[2]
            pending.extend(value if isinstance(value, (list, tuple)) else (value,))
    payloads = interrupt_payloads({"__interrupt__": pending})
    # An empty mapping distinguishes a graph checkpoint without a unique
    # interrupt from a legacy boolean probe with no binding information.
    return True, payloads[0] if len(pending) == len(payloads) == 1 else {}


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
        interrupt = None
        observed = None
        if checkpoint_exists is None:
            if self.checkpoint_probe is None:
                raise AgentHubError(
                    "CHECKPOINT_PROBE_NOT_CONFIGURED",
                    "Checkpoint reconciliation is not configured.",
                    503,
                )
            if isinstance(self.checkpoint_probe, PostgresCheckpointProbe):
                async with self.session_factory() as session:
                    observed = await session.scalar(
                        select(AgentRun).where(
                            AgentRun.workspace_id == UUID(context.workspace_id),
                            AgentRun.id == run_id,
                        )
                    )
            checkpoint_exists, interrupt = await _probe_approval_checkpoint(
                self.checkpoint_probe, context.workspace_id, run_id
            )
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .where(AgentRun.workspace_id == UUID(context.workspace_id), AgentRun.id == run_id)
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            if _live_lease(run, datetime.now(UTC)) or (
                observed is not None
                and (observed.status, observed.waiting_approval_id, observed.execution_owner)
                != (run.status, run.waiting_approval_id, run.execution_owner)
            ):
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
                interrupt=interrupt,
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
                        AgentRun.execution_owner.is_not(None),
                        AgentRun.execution_lease_expires_at <= now,
                    )
                    .order_by(AgentRun.execution_lease_expires_at, AgentRun.id)
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
            )
            # Use the remaining slots before the ordinary stale/probe cursor.
            # Neither a checkpoint outage nor a pending vote extends a deadline.
            if len(expired) < batch_size:
                expired.extend(
                    await session.scalars(_due_approval_waits(now, batch_size - len(expired)))
                )
            expired_ids = [run.id for run in expired]
            result["scanned"] = len(expired)
            for run, run_id in zip(expired, expired_ids, strict=True):
                try:
                    async with session.begin_nested():
                        changed, _ = await _reconcile_locked(
                            session, run, exists=False, wall_expired=run.execution_owner is None
                        )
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
                exists, interrupt = await _probe_approval_checkpoint(
                    self.checkpoint_probe, candidate.workspace_id, candidate.id
                )
                async with self.session_factory() as session:
                    run = await session.scalar(
                        select(AgentRun)
                        .where(
                            AgentRun.workspace_id == candidate.workspace_id,
                            AgentRun.id == candidate.id,
                            AgentRun.reconciled_at == candidate.reconciled_at,
                            AgentRun.status == candidate.status,
                            AgentRun.waiting_approval_id == candidate.waiting_approval_id,
                            AgentRun.execution_owner == candidate.execution_owner,
                        )
                        .with_for_update()
                    )
                    if run is None or _live_lease(run, datetime.now(UTC)):
                        continue
                    changed, approvals = await _reconcile_locked(session, run, exists, interrupt)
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
    session: AsyncSession,
    run: AgentRun,
    exists: bool,
    interrupt: Mapping[str, object] | None = None,
    *,
    wall_expired: bool = False,
) -> tuple[bool, list[Approval]]:
    before = (run.status, run.failure_code)
    before_owner = run.execution_owner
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
    if (
        run.status == "WAITING_APPROVAL"
        and run.execution_owner is None
        and not _live_lease(run, now)
        and (wall_expired or await wall_budget(session, run) == 0)
    ):
        # Recheck under the Run lock, including ordinary probes that crossed
        # the deadline. Close pending decisions without inventing action results.
        uncertain = any(a.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for a in approvals)
        for approval in approvals:
            if approval.decision_status == ApprovalDecisionStatus.PENDING:
                approval.decision_status = ApprovalDecisionStatus.EXPIRED
                approval.decided_at = now
        run.status = "NEEDS_ATTENTION" if uncertain else "FAILED"
        run.failure_code = "ACTION_RECONCILIATION_REQUIRED" if uncertain else "AGENT_WALL_TIMEOUT"
        run.completed_at = now
        run.waiting_approval_id = None
        run.resume_pending = False
        run.event_log_complete = False
        run.subtask_checkpoints = None
        await append_run_terminal_event(
            session, run, request_id=f"approval-reconciliation:{run.id}"
        )
        await _append_reconciliation_step(
            session, run, old_status=before_status, reason="approval_wait_wall_timeout"
        )
        return True, approvals
    pending, expired_count = _pending_after_expiration(run, approvals, now)
    _apply_reconciliation_transition(
        run,
        pending,
        exists,
        approvals=approvals,
        interrupt=interrupt,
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
        or before_owner != run.execution_owner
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
    interrupt: Mapping[str, object] | None = None,
) -> None:
    all_approvals = approvals or pending
    before_status = run.status
    now = datetime.now(UTC)
    if _live_lease(run, now):
        return
    expired_owner = bool(getattr(run, "execution_owner", None))
    if expired_owner:
        # A crash after the terminal commit can strand the lease and
        # permanently exclude the Run from retention. Preserve that commit.
        run.execution_owner = None
        run.execution_lease_expires_at = None
        if run.status in {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"}:
            run.status = "NEEDS_ATTENTION"
            run.event_log_complete = False
            run.failure_code = "RUN_EXECUTION_LEASE_EXPIRED"
            run.resume_pending = False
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
    if run.status in {"RUNNING", "WAITING_APPROVAL"} and any(
        row.execution_status == "UNKNOWN_OUTCOME" for row in all_approvals
    ):
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
        run.resume_pending = False
        run.event_log_complete = False
        return
    if (
        run.status in {"RUNNING", "WAITING_APPROVAL"}
        and interrupt is not None
        and (run.status == "WAITING_APPROVAL" or pending or interrupt)
    ):
        # A crash after writing the interrupt may leave the pointer null or
        # referring to the previous wait. Never infer the new one from row order.
        anchor = next(
            (
                row
                for row in all_approvals
                if str(row.id) == interrupt.get("approval_id")
                and row.logical_action_id == interrupt.get("logical_action_id")
                and row.agent_version_id == run.agent_version_id
            ),
            None,
        )
        if anchor is None or (
            run.status == "WAITING_APPROVAL" and run.waiting_approval_id not in (None, anchor.id)
        ):
            run.status = "NEEDS_ATTENTION"
            run.failure_code = "APPROVAL_CHECKPOINT_INVALID"
            run.resume_pending = False
        else:
            run.status = "WAITING_APPROVAL"
            run.waiting_approval_id = anchor.id
            run.resume_pending = anchor.decision_status != "PENDING"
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
        run.resume_pending = False
    if run.status == "CANCEL_REQUESTED" and any(
        approval.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for approval in all_approvals
    ):
        run.status = "NEEDS_ATTENTION"
        run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
    elif run.status == "CANCEL_REQUESTED":
        run.status = "CANCELLED"
        run.failure_code = None
    if run.status == "WAITING_APPROVAL" and checkpoint_exists:
        active = getattr(run, "waiting_approval_id", None)
        if active is not None or not pending:
            run.resume_pending = any(
                a.decision_status != "PENDING" and (active is None or a.id == active)
                for a in all_approvals
            )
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
