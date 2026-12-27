"""Small, idempotent reconciliation operations for durable approval state."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import case, desc, extract, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from packages.agent_runtime.adapters.langgraph import (
    CheckpointProbe,
    PostgresCheckpointProbe,
)
from packages.agent_runtime.event_store import append_approval_wait_event, append_run_terminal_event
from packages.agent_runtime.graph.execution_lease import (
    FENCED_APPROVAL_STATES,
    cancelled_before_dispatch,
    fence_approval_recovery,
)
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.run_limits import wall_budget
from packages.agent_runtime.run_transitions import (
    apply_approval_state,
    has_unknown_delegation,
    mark_terminal,
    owns_execution,
)
from packages.approvals.claim_state import (
    MANUAL_OUTCOMES,
    cancel_locked_decisions,
    interrupt_claim,
    never_claimed,
)
from packages.approvals.completed_checkpoint import (
    frozen_sources_match,
    pending_approval_payload,
)
from packages.approvals.contracts import ApprovalDecisionStatus, compute_logical_action_id
from packages.approvals.models import Approval
from packages.approvals.service import _close_reconciled_run
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.contracts import ToolDefinition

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
        .options(undefer(AgentRun.subtask_checkpoints))
        .join(
            AgentVersion,
            (AgentVersion.workspace_id == AgentRun.workspace_id)
            & (AgentVersion.id == AgentRun.agent_version_id),
        )
        .where(
            AgentRun.is_evaluation.is_(False),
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
    config = adapter.config_for_run(workspace_id, run_id)
    async with adapter.checkpointer() as saver:
        checkpoint = await saver.aget_tuple(config)
    if checkpoint is None:
        return False, None
    # Only a genuinely absent interrupt may fall through to completed_anchor.
    invalid = {"invalid": True}
    try:
        head = checkpoint.checkpoint
        actual = checkpoint.config["configurable"]
        expected = config["configurable"]
        if (
            not isinstance(head["id"], str)
            or not head["id"]
            or actual["checkpoint_id"] != head["id"]
            or actual["thread_id"] != expected["thread_id"]
            or actual["checkpoint_ns"] != expected["checkpoint_ns"]
        ):
            return True, invalid
        if not any(w[1] == "__interrupt__" for w in checkpoint.pending_writes or ()):
            return True, {}
        payload = pending_approval_payload(checkpoint)
        if payload is None:
            return True, invalid
        return True, {**payload, "_channels": head["channel_values"]}
    except (AttributeError, IndexError, KeyError, TypeError):
        return True, invalid


def _valid_interrupt(run, approvals, interrupt):
    """Bind each remaining human approval to its original policy input."""
    try:
        channels = interrupt["_channels"]
        calls = channels["pending_tool_calls"]
        definitions = channels["tool_definitions"]
        round_no = channels["model_round_count"]
        if (
            {k for k in channels if k.startswith("branch:to:")} != {"branch:to:policy"}
            or not frozen_sources_match(run, channels)
            or channels["run_id"] != str(run.id)
            or channels["agent_version_id"] != str(run.agent_version_id)
            or channels.get("run_status")
            or channels.get("failure_code")
            or channels.get("final_output") is not None
            or type(round_no) is not int
            or round_no < 1
            or not isinstance(calls, list)
            or channels["proposed_tool_calls"] != calls
        ):
            return False
        rows = {str(row.id): row for row in approvals}
        anchor = rows[interrupt["approval_id"]]
        if (
            interrupt["logical_action_id"] != anchor.logical_action_id
            or interrupt["tool_identity"] != anchor.tool_identity
            or ("approval_batch" in interrupt) != (channels.get("approval_batch_version") == 1)
        ):
            return False
        bindings = interrupt.get("approval_batch", [interrupt])
        if (
            not isinstance(bindings, list)
            or not bindings
            or bindings[0]["approval_id"] != str(anchor.id)
        ):
            return False
        index = 0
        seen = set()
        for binding in bindings:
            row = rows[binding["approval_id"]]
            if (
                row.id in seen
                or row.logical_action_id != binding["logical_action_id"]
                or row.workspace_id != run.workspace_id
                or row.run_id != run.id
                or row.idempotency_key != row.logical_action_id
                or row.agent_version_id != run.agent_version_id
                or row.requested_by != run.created_by
                or row.proposal_round != round_no
                or row.decision_source == "DELEGATED"
                or row.decision_status == "CANCELLED"
                or not never_claimed(row)
                or canonical_json_hash(row.canonical_arguments) != row.canonical_args_hash
            ):
                return False
            seen.add(row.id)
            definition = definitions[row.tool_identity]
            if (
                not isinstance(definition, ToolDefinition)
                or definition.identity != row.tool_identity
                or definition.revision_id != row.tool_revision_id
            ):
                return False
            while index < len(calls):
                call = calls[index]
                index += 1
                if (
                    call["name"] == row.tool_identity
                    and not call.get("invalid_code")
                    and call["proposal_ordinal"] == index - 1
                    and canonical_json_hash(call["arguments"]) == row.canonical_args_hash
                    and compute_logical_action_id(
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        tool_revision_id=row.tool_revision_id,
                        canonical_args_hash=row.canonical_args_hash,
                        proposal_ordinal=round_no * 1000 + index - 1,
                    )
                    == row.logical_action_id
                ):
                    break
            else:
                return False
        return all(a.id in seen or a.decision_status != "PENDING" for a in approvals)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _actions(run):
    return (
        select(Approval)
        .where(Approval.workspace_id == run.workspace_id, Approval.run_id == run.id)
        .order_by(Approval.id)
    )


def _action_snapshot(rows):
    return [tuple(getattr(row, col.key) for col in Approval.__table__.columns) for row in rows]


def _run_snapshot(run):
    return (
        run.status,
        run.failure_code,
        run.waiting_approval_id,
        run.resume_pending,
        run.execution_owner,
        run.execution_lease_expires_at,
        run.reconciled_at,
        run.agent_version_id,
        run.resolved_spec_hash,
        getattr(run, "effective_knowledge_snapshots", None),
        getattr(run, "effective_wiki_publications", None),
        run.created_by,
        run.completed_at,
        getattr(run, "subtask_checkpoints", None),
    )


def _fenced(run):
    return run.status == "NEEDS_ATTENTION" and run.failure_code in FENCED_APPROVAL_STATES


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
        if checkpoint_exists is None and self.checkpoint_probe is None:
            raise AgentHubError(
                "CHECKPOINT_PROBE_NOT_CONFIGURED",
                "Checkpoint reconciliation is not configured.",
                503,
            )
        run, _, _ = await self._recover(
            UUID(context.workspace_id),
            run_id,
            checkpoint_exists=checkpoint_exists,
            request_id=context.request_id,
        )
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
        return run

    async def _recover(
        self, workspace_id, run_id, *, checkpoint_exists=None, request_id=None, candidate=None
    ):
        probe = self.checkpoint_probe
        durable = checkpoint_exists is None and isinstance(probe, PostgresCheckpointProbe)
        query = (
            select(AgentRun)
            .options(undefer(AgentRun.subtask_checkpoints))
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id == run_id,
                AgentRun.is_evaluation.is_(False),
            )
            .with_for_update()
        )
        async with self.session_factory() as session:
            run = await session.scalar(query)
            if (
                run is None
                or _live_lease(run, datetime.now(UTC))
                or (candidate is not None and _run_snapshot(run) != _run_snapshot(candidate))
            ):
                return run, False, []
            if _fenced(run) and not durable:
                return run, False, []
            # Manual outcomes are terminal action facts. No saver read can
            # authorize a replay or supply a missing model answer.
            if (
                run.execution_owner
                or checkpoint_exists is not None
                or (run.status == "NEEDS_ATTENTION" and not _fenced(run))
            ):
                changed, rows = await _reconcile_locked(
                    session,
                    run,
                    bool(checkpoint_exists),
                    request_id=request_id,
                    fence=durable,
                )
                await session.commit()
                await session.refresh(run, attribute_names=list(AgentRun.__table__.columns.keys()))
                if not durable or not _fenced(run):
                    return run, changed, rows
            observed = _run_snapshot(run)
            approvals = list(await session.scalars(_actions(run))) if durable else []
            actions = _action_snapshot(approvals)

        # The saver uses its own connection. Never hold a Run or Approval lock
        # while reading it, including when verifying an already committed action.
        exists, interrupt = await _probe_approval_checkpoint(probe, workspace_id, run_id)
        completed = None
        if durable and interrupt:
            if not _valid_interrupt(run, approvals, interrupt):
                interrupt = {"invalid": True}
        elif (
            durable
            and exists
            and interrupt == {}
            and (run.status in {"RUNNING", "WAITING_APPROVAL"} or _fenced(run))
            and any(a.execution_status == "SUCCEEDED" for a in approvals)
            and not any(a.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for a in approvals)
        ):
            from packages.approvals.completed_checkpoint import completed_anchor

            completed = await completed_anchor(probe, run, approvals)

        async with self.session_factory() as session:
            run = await session.scalar(query)
            if run is None or _run_snapshot(run) != observed or _live_lease(run, datetime.now(UTC)):
                return run, False, []
            rows = list(await session.scalars(_actions(run).with_for_update()))
            if durable and _action_snapshot(rows) != actions:
                if not any(a.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for a in rows):
                    return run, False, []
                # New uncertainty outranks even a previously verified receipt.
                completed = None
                interrupt = {"invalid": True}
            if durable and (interrupt or completed is not None) and approvals:
                version_hash = await session.scalar(
                    select(AgentVersion.resolved_spec_hash).where(
                        AgentVersion.workspace_id == run.workspace_id,
                        AgentVersion.id == run.agent_version_id,
                    )
                )
                if not version_hash or version_hash != run.resolved_spec_hash:
                    completed = None
                    interrupt = {"invalid": True}
            changed, rows = await _reconcile_locked(
                session,
                run,
                exists,
                interrupt,
                request_id=request_id,
                approvals=rows,
                completed=completed,
                verified=durable,
            )
            await session.commit()
            await session.refresh(run, attribute_names=list(AgentRun.__table__.columns.keys()))
            return run, changed, rows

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
        fenced = []
        # Fence lost executions under the original row locks. No checkpoint
        # read (or broker call) is needed to establish loss of ownership.
        async with self.session_factory() as session:
            # Leave room for deadlines during sustained lease loss. A single
            # slot still prioritizes fencing. Return unused capacity to leases.
            reserve = max(1, batch_size // 4) if batch_size > 1 else 0
            leases = (
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.is_evaluation.is_(False),
                    AgentRun.execution_owner.is_not(None),
                    AgentRun.execution_lease_expires_at <= now,
                )
                .order_by(AgentRun.execution_lease_expires_at, AgentRun.id)
                .with_for_update(skip_locked=True)
            )
            expired = list(await session.scalars(leases.limit(batch_size - reserve)))
            if len(expired) < batch_size:
                full = len(expired) == batch_size - reserve
                expired.extend(
                    await session.scalars(_due_approval_waits(now, batch_size - len(expired)))
                )
                if full and len(expired) < batch_size:
                    # SKIP LOCKED does not skip our own locks.
                    expired.extend(
                        await session.scalars(
                            leases.where(AgentRun.id.not_in([row.id for row in expired])).limit(
                                batch_size - len(expired)
                            )
                        )
                    )
            expired_ids = [run.id for run in expired]
            result["scanned"] = len(expired)
            for run, run_id in zip(expired, expired_ids, strict=True):
                try:
                    async with session.begin_nested():
                        changed, _ = await _reconcile_locked(
                            session,
                            run,
                            exists=False,
                            wall_expired=run.execution_owner is None,
                            fence=isinstance(self.checkpoint_probe, PostgresCheckpointProbe),
                        )
                    if _fenced(run):
                        fenced.append(run)
                    result["changed"] += int(changed)
                except Exception:
                    result["errors"] += 1
                    logger.exception(
                        "expired_run_reconciliation_failed", extra={"run_id": str(run_id)}
                    )
            await session.commit()
        remaining = batch_size - len(expired_ids)
        async with self.session_factory() as session:
            candidates = list(
                await session.scalars(
                    select(AgentRun)
                    .options(undefer(AgentRun.subtask_checkpoints))
                    .where(
                        AgentRun.is_evaluation.is_(False),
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
                        or_(
                            AgentRun.started_at <= cutoff,
                            AgentRun.failure_code.in_(FENCED_APPROVAL_STATES.keys()),
                        ),
                        AgentRun.id.not_in(expired_ids),
                        or_(
                            AgentRun.reconciled_at.is_(None), AgentRun.reconciled_at < probe_before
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
        for candidate in [*fenced, *candidates]:
            try:
                run, changed, approvals = await self._recover(
                    candidate.workspace_id, candidate.id, candidate=candidate
                )
                if run is None:
                    continue
                if candidate.id not in expired_ids:
                    result["changed"] += int(changed)
                if (
                    self.resume_dispatch is not None
                    and not getattr(run, "is_evaluation", False)
                    and run.status == "WAITING_APPROVAL"
                    and run.execution_owner is None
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
    owner = getattr(run, "execution_owner", None)
    return bool(owner and owns_execution(run, owner, now))


async def _reconcile_locked(
    session: AsyncSession,
    run: AgentRun,
    exists: bool,
    interrupt: Mapping[str, object] | None = None,
    *,
    wall_expired: bool = False,
    fence: bool = False,
    verified: bool = False,
    approvals: list[Approval] | None = None,
    completed: UUID | None = None,
    request_id: str | None = None,
) -> tuple[bool, list[Approval]]:
    request_id = request_id or f"approval-reconciliation:{run.id}"
    now = datetime.now(UTC)
    if _live_lease(run, now):
        return False, []
    before = (run.status, run.failure_code)
    before_lease = (run.execution_owner, run.execution_lease_expires_at)
    before_completed_at = run.completed_at
    before_wait = (run.waiting_approval_id, run.resume_pending)
    if approvals is None:
        approvals = list(await session.scalars(_actions(run).with_for_update()))
    if (
        run.status == "NEEDS_ATTENTION"
        and any(a.execution_status in MANUAL_OUTCOMES for a in approvals)
        and await _close_reconciled_run(session, run, now, locked_approvals=approvals)
    ):
        run.reconciled_at = now
        await append_run_terminal_event(session, run, request_id=request_id)
        await _append_reconciliation_step(
            session, run, old_status=before[0], reason="action_reconciled"
        )
        return True, approvals
    if (
        fence
        and run.execution_owner
        and not has_unknown_delegation(run)
        and fence_approval_recovery(run, approvals)
    ):
        return True, approvals
    recovering = verified and _fenced(run)
    # Restore the pre-fence state only in the decision, never on the ORM row.
    before_status = FENCED_APPROVAL_STATES[run.failure_code] if recovering else run.status
    run.reconciled_at = now
    if (
        (run.status == "WAITING_APPROVAL" or recovering)
        and run.execution_owner is None
        and (wall_expired or await wall_budget(session, run) == 0)
    ):
        # Recheck under the Run lock, including ordinary probes that crossed
        # the deadline. Close pending decisions without inventing action results.
        uncertain = any(a.execution_status in {"CLAIMED", "UNKNOWN_OUTCOME"} for a in approvals)
        for approval in approvals:
            interrupt_claim(approval)
            if approval.decision_status == ApprovalDecisionStatus.PENDING:
                approval.decision_status = ApprovalDecisionStatus.EXPIRED
                approval.decided_at = now
        run.execution_lease_expires_at = None
        mark_terminal(
            run,
            "NEEDS_ATTENTION" if uncertain else "FAILED",
            "ACTION_RECONCILIATION_REQUIRED" if uncertain else "AGENT_WALL_TIMEOUT",
            now,
        )
        run.event_log_complete = False
        await append_run_terminal_event(session, run, request_id=request_id)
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
        stale=recovering or _run_is_stale(run, now),
        completed=completed,
        recovering=recovering,
    )
    if before != (run.status, run.failure_code) and not (
        recovering and before_status == run.status == "WAITING_APPROVAL"
    ):
        await _record_run_boundary(session, run, pending, request_id=request_id)
    changed = (
        before != (run.status, run.failure_code)
        or before_lease != (run.execution_owner, run.execution_lease_expires_at)
        or before_completed_at != run.completed_at
        or before_wait != (run.waiting_approval_id, run.resume_pending)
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


@dataclass(frozen=True)
class _ApprovalState:
    status: str
    failure_code: str | None = None
    waiting_approval_id: UUID | None = None
    resume_pending: bool = False


def _apply_reconciliation_transition(
    run: AgentRun,
    pending: list[Approval],
    checkpoint_exists: bool,
    *,
    approvals: list[Approval] | None = None,
    stale: bool = False,
    recovering: bool = False,
    completed: UUID | None = None,
    interrupt: Mapping[str, object] | None = None,
) -> None:
    now = datetime.now(UTC)
    if _live_lease(run, now):
        return
    rows = approvals if approvals is not None else pending
    expired_owner = bool(getattr(run, "execution_owner", None))
    if expired_owner or getattr(run, "execution_lease_expires_at", None) is not None:
        run.execution_owner = None
        run.execution_lease_expires_at = None
    if stale or expired_owner:
        for approval in rows:
            interrupt_claim(approval)

    decision = _approval_state(
        run,
        pending,
        rows,
        checkpoint_exists,
        expired_owner=expired_owner,
        stale=stale,
        recovering=recovering,
        completed=completed,
        interrupt=interrupt,
    )
    if decision.status == "CANCELLED":
        cancel_locked_decisions(pending, now)
    before = (run.status, run.failure_code)
    completed_at = getattr(run, "completed_at", None)
    if decision.status in {"RUNNING", "WAITING_APPROVAL"}:
        completed_at = None
    if decision.status in {"NEEDS_ATTENTION", "CANCELLED"} or has_unknown_delegation(run):
        completed_at = completed_at or now
    apply_approval_state(
        run,
        status=decision.status,
        failure_code=decision.failure_code,
        waiting_approval_id=decision.waiting_approval_id,
        resume_pending=decision.resume_pending,
        completed_at=completed_at,
    )
    if before != (run.status, run.failure_code) or completed is not None:
        run.event_log_complete = False


def _approval_state(
    run: AgentRun,
    pending: list[Approval],
    rows: list[Approval],
    checkpoint_exists: bool,
    *,
    expired_owner: bool,
    stale: bool,
    recovering: bool,
    completed: UUID | None,
    interrupt: Mapping[str, object] | None,
) -> _ApprovalState:
    status = FENCED_APPROVAL_STATES[run.failure_code] if recovering else run.status
    active = getattr(run, "waiting_approval_id", None)
    # Retain an existing attention reason (especially access revocation).
    # A stale claim still becomes UNKNOWN_OUTCOME on the action itself.
    if status == "NEEDS_ATTENTION":
        return _ApprovalState(status, run.failure_code, active)
    outcomes = {row.execution_status for row in rows}
    if outcomes & {"CLAIMED", "UNKNOWN_OUTCOME"}:
        return _ApprovalState("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
    if status not in {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"}:
        return _ApprovalState(status, run.failure_code)
    if outcomes & MANUAL_OUTCOMES:
        # A human conclusion is not a durable graph receipt or a new dispatch permit.
        return _ApprovalState("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
    if expired_owner and not cancelled_before_dispatch(run, rows):
        return _ApprovalState("NEEDS_ATTENTION", "RUN_EXECUTION_LEASE_EXPIRED")
    if status == "CANCEL_REQUESTED":
        # A detached cancellation may have no approval at all. A persisted
        # wait or receipt still requires proof even after the owner was cleared.
        if (
            not expired_owner
            and (
                active is not None
                or outcomes - {"NOT_STARTED"}
                or any(a.decision_status != "PENDING" for a in rows)
            )
            and not cancelled_before_dispatch(run, rows)
        ):
            return _ApprovalState("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
        return _ApprovalState("CANCELLED")

    invalid = _ApprovalState("NEEDS_ATTENTION", "APPROVAL_CHECKPOINT_INVALID")
    missing = _ApprovalState("NEEDS_ATTENTION", "APPROVAL_CHECKPOINT_MISSING")
    if recovering and (not checkpoint_exists or (not interrupt and completed is None)):
        return invalid if checkpoint_exists else missing
    if completed is not None:
        anchor = next((a for a in rows if a.id == completed), None)
        if (
            checkpoint_exists
            and interrupt == {}
            and not pending
            and anchor is not None
            and anchor.agent_version_id == run.agent_version_id
            and (
                (anchor.decision_status == "APPROVED" and anchor.execution_status == "SUCCEEDED")
                or (
                    anchor.decision_status in {"DENIED", "EXPIRED"}
                    and never_claimed(anchor)
                    and any(
                        a.proposal_round == anchor.proposal_round
                        and a.execution_status == "SUCCEEDED"
                        for a in rows
                    )
                )
            )
            and active == completed
        ):
            return _ApprovalState(
                "WAITING_APPROVAL", waiting_approval_id=completed, resume_pending=True
            )
        return invalid

    if interrupt is not None and (
        status == "WAITING_APPROVAL"
        or pending
        or interrupt
        or recovering
        or any(a.execution_status == "SUCCEEDED" for a in rows)
    ):
        # A new interrupt may supersede the consumed pointer only while running.
        anchor = next(
            (
                row
                for row in rows
                if str(row.id) == interrupt.get("approval_id")
                and row.logical_action_id == interrupt.get("logical_action_id")
                and row.agent_version_id == run.agent_version_id
            ),
            None,
        )
        if anchor is None or (status == "WAITING_APPROVAL" and active not in (None, anchor.id)):
            return invalid
        if not checkpoint_exists:
            return missing
        return _ApprovalState(
            "WAITING_APPROVAL",
            waiting_approval_id=anchor.id,
            resume_pending=anchor.decision_status != "PENDING",
        )
    if status == "RUNNING" and not pending:
        if stale and not checkpoint_exists:
            return _ApprovalState("NEEDS_ATTENTION", "RUN_CHECKPOINT_MISSING")
        return _ApprovalState(
            status, run.failure_code, active, getattr(run, "resume_pending", False)
        )
    if not checkpoint_exists:
        return missing
    if active is None and len(pending) == 1:
        active = pending[0].id
    resume = (active is not None or not pending) and any(
        a.decision_status != "PENDING" and (active is None or a.id == active) for a in rows
    )
    return _ApprovalState("WAITING_APPROVAL", waiting_approval_id=active, resume_pending=resume)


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
