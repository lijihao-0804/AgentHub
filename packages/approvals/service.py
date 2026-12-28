"""Short-transaction Approval persistence and state transitions."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from packages.agent_runtime.coach_scope import ordinary_run
from packages.agent_runtime.event_store import append_run_terminal_event
from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.night_recovery import verify_ticket_adaptive
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt
from packages.agent_runtime.run_transitions import (
    apply_approval_state,
    has_unknown_delegation,
    mark_terminal,
    owns_execution,
)
from packages.approvals.claim_state import MANUAL_OUTCOMES, never_claimed
from packages.approvals.contracts import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalTransitionError,
    canonicalize_arguments,
    compute_logical_action_id,
    transition_execution,
)
from packages.approvals.delegation import (
    lock_preferences,
    locked_actor_permissions,
    route_new_approval,
)
from packages.approvals.evidence import ApprovalEvidencePort, ApprovalScope, require_evidence
from packages.approvals.models import Approval, PersonalApprovalRun
from packages.approvals.receipt_connector import (
    ReceiptConnector,
    ReceiptEvidence,
    query_action_receipt,
)
from packages.control_plane.audit import append_audit
from packages.control_plane.models import OrganizationMembership
from packages.control_plane.rbac import APPROVE_ACTION, RECONCILE_ACTION, RUN_ACTION, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings, get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import current_action_claim
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.contracts import ToolDefinition, ToolEffect, ToolRisk
from packages.tools.runtime import PublishedToolResolver


def _production_approval():
    return (
        select(AgentRun.id)
        .where(
            AgentRun.workspace_id == Approval.workspace_id,
            AgentRun.id == Approval.run_id,
            AgentRun.is_evaluation.is_(False),
        )
        .exists()
    )


async def action_time(session: AsyncSession) -> datetime:
    """Timestamp the locked receipt on the same clock as the approval decision."""
    return (await session.execute(select(func.clock_timestamp()))).scalar_one()


_ReceiptDetails = tuple[ApprovalExecutionStatus, UUID, str, str]
# Pinned for one paired lookup only. The operator may differ from the requester.
_PairedIdentity = tuple[
    UUID, UUID, UUID, UUID, UUID | None, str, datetime | None, datetime | None
]
_PairedDetails = tuple[ApprovalExecutionStatus, UUID, str, str, _PairedIdentity]


def _paired_identity(actor: UUID, row: Approval) -> _PairedIdentity:
    # Compare immutable values across sessions, not just the row's current self-consistency.
    return (
        actor,
        row.run_id,
        row.requested_by,
        row.agent_version_id,
        row.tool_revision_id,
        row.canonical_args_hash,
        row.claimed_at,
        row.dispatch_started_at,
    )


class ApprovalService:
    """Owns approval business state; routes and graph nodes call this service."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        approval_evidence: ApprovalEvidencePort | None = None,
        ttl_seconds: int = 3_600,
        settings: Settings | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.ttl_seconds = ttl_seconds
        self.settings = settings
        self.approval_evidence = approval_evidence

    async def _approval_scope(
        self, session: AsyncSession, context: WorkspaceExecutionContext, run: AgentRun
    ) -> ApprovalScope:
        scope = await require_evidence(self.approval_evidence).resolve(
            session, workspace_id=_workspace_uuid(context), run_id=run.id, actor_id=run.created_by
        )
        if context.execution_origin == "EVALUATION" and scope.origin == "API":
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        return scope

    async def create_or_get(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        agent_version_id: UUID,
        tool_revision_id: UUID | None,
        tool_identity: str,
        arguments: Mapping[str, Any],
        input_schema: Mapping[str, Any],
        proposal_ordinal: int,
        owner: str | None = None,
        expires_at: datetime | None = None,
        definition: ToolDefinition | None = None,
    ) -> Approval:
        workspace_id = _workspace_uuid(context)
        requested_by = _user_uuid(context)
        canonical_arguments, args_hash = canonicalize_arguments(arguments, input_schema)
        logical_action_id = compute_logical_action_id(
            workspace_id=workspace_id,
            run_id=run_id,
            tool_revision_id=tool_revision_id,
            canonical_args_hash=args_hash,
            proposal_ordinal=proposal_ordinal,
        )
        if expires_at is None:
            expires_at = datetime.now(UTC) + timedelta(seconds=self.ttl_seconds)
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id == run_id,
                    AgentRun.agent_version_id == agent_version_id,
                    AgentRun.created_by == requested_by,
                )
                .with_for_update()
            )
            if run is None:
                raise AgentHubError(
                    "APPROVAL_RUN_MISMATCH",
                    "The proposal does not belong to this run actor and version.",
                    409,
                )
            scope = await self._approval_scope(session, context, run)
            existing = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == workspace_id,
                    Approval.logical_action_id == logical_action_id,
                )
            )
            if existing is not None:
                return existing
            if run.status in {"CANCEL_REQUESTED", "CANCELLED"}:
                raise AgentHubError("RUN_CANCELLED", "The run was cancelled.", 409)
            await _require_proposal_owner(session, run, owner)
            approval = Approval(
                id=uuid4(),
                workspace_id=workspace_id,
                run_id=run_id,
                agent_version_id=agent_version_id,
                logical_action_id=logical_action_id,
                tool_revision_id=tool_revision_id,
                tool_identity=tool_identity,
                canonical_arguments=canonical_arguments,
                canonical_args_hash=args_hash,
                requested_by=requested_by,
                expires_at=expires_at,
                idempotency_key=logical_action_id,
            )
            # The graph encodes round * 1000 + call index in the stable ordinal.
            approval.proposal_round = proposal_ordinal // 1000
            settings = self.settings or get_settings()
            dual = getattr(settings, "approval_dual_high_risk", False)
            personal = (
                definition is not None
                and await session.get(PersonalApprovalRun, (workspace_id, run_id)) is not None
            )
            approval.required_approvals = 1
            if dual or personal:
                frozen = await PublishedToolResolver(session).resolve(
                    workspace_id=workspace_id,
                    agent_version_id=agent_version_id,
                    tool_identity=tool_identity,
                )
                if (
                    frozen.revision_id != tool_revision_id
                    or frozen.identity != tool_identity
                    or (
                        definition is not None
                        and (
                            definition.revision_id != tool_revision_id
                            or definition.identity != tool_identity
                            or frozen.spec_hash != definition.spec_hash
                        )
                    )
                ):
                    raise AgentHubError(
                        "APPROVAL_TOOL_MISMATCH",
                        "The proposal does not match its published binding.",
                        409,
                    )
                canonicalize_arguments(arguments, frozen.input_schema)
                if dual and frozen.risk_level == ToolRisk.HIGH:
                    approval.required_approvals = 2
                    approval.routing_reason = "DUAL_CONTROL"
                elif personal and expires_at > datetime.now(UTC) and run.status == "RUNNING":
                    await route_new_approval(session, context, approval, frozen)
            if dual or definition is not None:
                # Binding lookups and delegation locks can outlast the lease.
                await _require_proposal_owner(session, run, owner)
            if (
                approval.decision_source is None
                and scope.origin == "API"
                and context.execution_origin == "API"
                and not getattr(run, "is_evaluation", False)
                and (
                    getattr(settings, "approval_webhook_workspace_id", None) == workspace_id
                    or workspace_id in getattr(settings, "approval_webhooks", {})
                )
                and getattr(settings, "approval_webhook_enabled", False)
                and not settings.testing
            ):
                approval.notification_status = "QUEUED"
            session.add(approval)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = await session.scalar(
                    select(Approval).where(
                        Approval.workspace_id == workspace_id,
                        Approval.logical_action_id == logical_action_id,
                    )
                )
                if existing is None:
                    raise
                return existing
            await session.refresh(approval)
            return approval

    async def get(
        self, context: WorkspaceExecutionContext, approval_id: UUID, *, for_update: bool = False
    ) -> Approval:
        if "workspace_read" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        statement = select(Approval).where(
            Approval.workspace_id == _workspace_uuid(context), Approval.id == approval_id
        )
        if getattr(context, "execution_origin", "API") != "EVALUATION":
            statement = statement.where(_production_approval())
        if for_update:
            statement = statement.with_for_update()
        async with self.session_factory() as session:
            approval = await session.scalar(statement)
            if approval is None:
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            return approval

    async def list(self, context: WorkspaceExecutionContext) -> list[Approval]:
        if "workspace_read" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        async with self.session_factory() as session:
            result = await session.scalars(
                select(Approval)
                .where(Approval.workspace_id == _workspace_uuid(context), _production_approval())
                .order_by(Approval.created_at, Approval.id)
            )
            return list(result)

    async def list_page(
        self,
        context: WorkspaceExecutionContext,
        decision_filter: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Approval], int]:
        """Paged inbox listing, newest first.

        ``decision_filter`` narrows the inbox to a tab: ``PENDING`` keeps the
        undecided rows, ``DECIDED`` keeps every terminal decision. The total is
        the full filtered count so the client can show "loaded X of Y" across
        pages.
        """
        if "workspace_read" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        filters = [Approval.workspace_id == _workspace_uuid(context), _production_approval()]
        if decision_filter == "PENDING":
            filters.append(Approval.decision_status == ApprovalDecisionStatus.PENDING.value)
        elif decision_filter == "DECIDED":
            filters.append(
                Approval.decision_status.in_(
                    [
                        ApprovalDecisionStatus.APPROVED.value,
                        ApprovalDecisionStatus.DENIED.value,
                        ApprovalDecisionStatus.EXPIRED.value,
                        ApprovalDecisionStatus.CANCELLED.value,
                    ]
                )
            )
        async with self.session_factory() as session:
            total = await session.scalar(select(func.count()).select_from(Approval).where(*filters))
            result = await session.scalars(
                select(Approval)
                .where(*filters)
                .order_by(Approval.created_at.desc(), Approval.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), int(total or 0)

    async def list_for_run(
        self, context: WorkspaceExecutionContext, run_id: UUID
    ) -> list[Approval]:
        if "workspace_read" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        workspace_id = _workspace_uuid(context)
        async with self.session_factory() as session:
            run_exists = await session.scalar(
                select(AgentRun.id).where(
                    ordinary_run(),
                    AgentRun.is_evaluation.is_(False),
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id == run_id,
                )
            )
            if run_exists is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            result = await session.scalars(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.run_id == run_id,
                )
                .order_by(Approval.created_at, Approval.id)
            )
            return list(result)

    async def decide(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        *,
        decision: ApprovalDecisionStatus,
        reason: str | None = None,
    ) -> Approval:
        # Evaluation drivers resolve a separate approval operator. This internal
        # path records the decision only and never returns a production resume.
        rows, _, _ = await self._decide_batch(
            context, [approval_id], decision=decision, reason=reason, inbox=False
        )
        return rows[0]

    async def decide_batch(
        self,
        context: WorkspaceExecutionContext,
        approval_ids: list[UUID],
        *,
        decision: ApprovalDecisionStatus,
        reason: str | None = None,
    ) -> tuple[list[Approval], UUID | None, str]:
        """Commit one round atomically. Only the active checkpoint can be resumed."""
        return await self._decide_batch(
            context, approval_ids, decision=decision, reason=reason, inbox=True
        )

    async def _decide_batch(
        self,
        context: WorkspaceExecutionContext,
        approval_ids: list[UUID],
        *,
        decision: ApprovalDecisionStatus,
        reason: str | None,
        inbox: bool,
    ) -> tuple[list[Approval], UUID | None, str]:
        if APPROVE_ACTION not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission to decide approvals.", 403)
        if decision not in {ApprovalDecisionStatus.APPROVED, ApprovalDecisionStatus.DENIED}:
            raise AgentHubError(
                "INVALID_APPROVAL_DECISION", "The approval decision is invalid.", 422
            )
        decision = ApprovalDecisionStatus(decision)
        if not 1 <= len(approval_ids) <= 50 or len(set(approval_ids)) != len(approval_ids):
            raise AgentHubError(
                "INVALID_APPROVAL_BATCH", "Provide 1 to 50 distinct approvals.", 422
            )
        workspace_id = _workspace_uuid(context)
        user_id = _user_uuid(context)
        async with self.session_factory() as session:
            # Match reconciliation/cancellation lock order: Run, then Approval.
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id
                    == select(Approval.run_id)
                    .where(
                        Approval.workspace_id == workspace_id,
                        Approval.id == approval_ids[0],
                    )
                    .scalar_subquery(),
                )
                .with_for_update()
            )
            if run is None or (inbox and getattr(run, "is_evaluation", False)):
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            rows = {
                row.id: row
                for row in await session.scalars(
                    select(Approval)
                    .where(
                        Approval.workspace_id == workspace_id,
                        Approval.run_id == run.id,
                        Approval.id.in_(approval_ids),
                    )
                    .order_by(Approval.id)
                    .with_for_update()
                )
            }
            if len(rows) != len(approval_ids):
                raise AgentHubError(
                    "APPROVAL_NOT_FOUND", "The approval was not found in this run.", 404
                )
            if APPROVE_ACTION not in await locked_actor_permissions(session, context):
                raise AgentHubError(
                    "FORBIDDEN", "You do not have permission to decide approvals.", 403
                )
            if any(row.requested_by != run.created_by for row in rows.values()):
                raise AgentHubError("APPROVAL_RUN_MISMATCH", "Approval actor mismatch.", 409)
            scope = await self._approval_scope(session, context, run)
            if len(rows) > 1:
                rounds = {row.proposal_round for row in rows.values()}
                if (
                    None in rounds
                    or len(rounds) != 1
                    or run.status != "WAITING_APPROVAL"
                    or run.waiting_approval_id not in rows
                    or any(row.decision_status != "PENDING" for row in rows.values())
                ):
                    raise AgentHubError(
                        "INVALID_APPROVAL_BATCH",
                        "Select pending actions from the active round.",
                        409,
                    )
            pending = {row.id for row in rows.values() if row.decision_status == "PENDING"}
            for requester in sorted(
                {
                    row.requested_by
                    for row in rows.values()
                    if row.id in pending and row.routing_reason is not None
                }
            ):
                await lock_preferences(session, workspace_id, requester)
            now = await session.scalar(select(func.clock_timestamp()))
            expired_batch = len(rows) > 1 and any(
                row.expires_at is not None and row.expires_at <= now for row in rows.values()
            )
            for row in rows.values():
                # Expiry is a fact even when an atomic vote is rejected. Never
                # cast a partial vote or leave the expired active wait stranded.
                if expired_batch and (row.expires_at is None or row.expires_at > now):
                    continue
                if row.decision_status == "PENDING":
                    await self._record_decision(
                        session, context, row, decision, reason, now, workspace_id, user_id, scope
                    )
            active = run.waiting_approval_id
            run_status = run.status
            if active is None and len(rows) == 1:
                active = approval_ids[0]
            if active not in pending or rows[active].decision_status == "PENDING":
                active = None
            elif run_status in {"RUNNING", "WAITING_APPROVAL"}:
                apply_approval_state(
                    run,
                    status=run_status,
                    failure_code=getattr(run, "failure_code", None),
                    waiting_approval_id=run.waiting_approval_id,
                    resume_pending=True,
                    completed_at=getattr(run, "completed_at", None),
                )
                run_status = run.status
                if run_status == "NEEDS_ATTENTION":
                    run.completed_at = now
                    run.event_log_complete = False
                    await append_run_terminal_event(session, run, request_id=context.request_id)
            if run_status != "WAITING_APPROVAL":
                active = None
            if expired_batch:
                await session.commit()
                raise AgentHubError("APPROVAL_EXPIRED", "A selected approval has expired.", 409)
            # Load server-managed updated_at values once, under the same locks.
            await session.flush()
            refreshed = await session.scalars(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.run_id == run.id,
                    Approval.id.in_(approval_ids),
                )
                .execution_options(populate_existing=True)
            )
            snapshots = {row.id: row for row in refreshed}
            result = [snapshots[key] for key in approval_ids]
            for row in result:
                session.expunge(row)
            await session.commit()
            return result, active, run_status

    async def _record_decision(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        approval: Approval,
        decision: ApprovalDecisionStatus,
        reason: str | None,
        now: datetime,
        workspace_id: UUID,
        user_id: UUID,
        scope: ApprovalScope,
    ) -> None:
        if approval.expires_at is not None and approval.expires_at <= now:
            approval.decision_status = ApprovalDecisionStatus.EXPIRED.value
            approval.decided_at = now
            return
        if decision is ApprovalDecisionStatus.APPROVED and approval.required_approvals == 2:
            if approval.requested_by == user_id:
                raise AgentHubError(
                    "SELF_APPROVAL_FORBIDDEN", "You cannot approve your own action.", 403
                )
            if approval.first_approved_by == user_id:
                return
            if approval.first_approved_by is None:
                approval.first_approved_by = user_id
                approval.first_approved_at = now
                append_audit(
                    session,
                    action="approval.vote",
                    resource_type="approval",
                    resource_id=str(approval.id),
                    request_id=context.request_id,
                    actor_user_id=user_id,
                    organization_id=_organization_uuid(context),
                    workspace_id=workspace_id,
                    safe_metadata={"approval_id": str(approval.id), "decision": "APPROVED"},
                )
                return
        if decision is ApprovalDecisionStatus.APPROVED and approval.requested_by == user_id:
            current_org_role = await session.scalar(
                select(OrganizationMembership.role)
                .where(
                    OrganizationMembership.organization_id == _organization_uuid(context),
                    OrganizationMembership.user_id == user_id,
                )
                .with_for_update(read=True)
            )
            if current_org_role not in {"OWNER", "ADMIN"}:
                raise AgentHubError(
                    "SELF_APPROVAL_FORBIDDEN", "You cannot approve your own action.", 403
                )
        approval.decision_status = decision.value
        approval.decision_source = "HUMAN"
        approval.decided_by = user_id
        approval.decided_at = now
        decision_metadata: dict[str, Any] = {
            "approval_id": str(approval.id),
            "logical_action_id": approval.logical_action_id,
            "tool_identity": approval.tool_identity,
            "decision": decision.value,
            "decision_source": "HUMAN",
        }
        # A denial is stronger with the human's words attached; the audit
        # log is the durable place for it, not the approval row itself.
        trimmed_reason = (reason or "").strip()
        if trimmed_reason:
            decision_metadata["reason"] = trimmed_reason[:500]
        append_audit(
            session,
            action="approval.decide",
            resource_type="approval",
            resource_id=str(approval.id),
            request_id=context.request_id,
            actor_user_id=user_id,
            organization_id=_organization_uuid(context),
            workspace_id=workspace_id,
            safe_metadata=decision_metadata,
        )
        await scope.record_decision(
            approval_id=approval.id,
            logical_action_id=approval.logical_action_id,
            tool_identity=approval.tool_identity,
            decision=decision.value,
        )

    async def claim_execution(
        self, context: WorkspaceExecutionContext, approval_id: UUID
    ) -> Approval | None:
        """Atomically claim one approved action; loser receives no execution lease."""

        workspace_id = _workspace_uuid(context)
        async with self.session_factory() as session:
            # Serialize with cancellation, reconciliation and the completion of a
            # sibling action. A lost response fences the whole Run, in either order.
            run = await _lock_action_run(session, workspace_id, approval_id)
            if run is None or run.status not in {"WAITING_APPROVAL", "RUNNING"}:
                return None
            claim = current_action_claim()
            if has_unknown_delegation(run) or not _can_claim(run, claim):
                return None
            if await _dispatch_blocked(session, workspace_id, run.id):
                return None
            claimed = await session.scalar(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.run_id == run.id,
                    Approval.id == approval_id,
                )
                .with_for_update()
            )
            # Lock waits can outlive an otherwise valid lease.
            if (
                claimed is None
                or not _matches_action(run, claimed, workspace_id)
                or not never_claimed(claimed)
                or (claim is not None and claimed.logical_action_id != claim[2])
                or not _can_claim(run, claim)
            ):
                return None
            stamp = await action_time(session)
            if not _can_claim(run, claim):
                return None
            claimed.execution_status = ApprovalExecutionStatus.CLAIMED.value
            claimed.claimed_at = stamp
            claimed.execution_attempt_count = 1
            await session.commit()
            return claimed

    async def authorize_dispatch(
        self,
        context: WorkspaceExecutionContext,
        claimed: Approval,
        *,
        run_id: UUID,
        owner: str | None,
        consume: bool,
        access_revoked: bool = False,
    ) -> bool:
        """Check the live owner and consume a single dispatch at the write boundary.

        Lock order matches cancellation and reconciliation. Never keep a transaction
        open across remote I/O. Once consumed, absence of a receipt proves nothing.
        """
        if (
            not owner
            or not claimed.claimed_at
            or claimed.execution_attempt_count != 1
            or claimed.dispatch_started_at is not None
            or claimed.run_id != run_id
            or (consume and access_revoked)
        ):
            return False
        workspace_id = _workspace_uuid(context)
        async with self.session_factory() as session:
            run = await _lock_action_run(session, workspace_id, claimed.id)
            if run is None or run.id != run_id or run.execution_owner != owner:
                return False
            if consume and _user_uuid(context) != run.created_by:
                # An independent approver may resume the graph, never substitute
                # their grants for the actor recorded on the locked Run.
                return False
            row = await session.scalar(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.id == claimed.id,
                    Approval.run_id == run_id,
                    Approval.agent_version_id == run.agent_version_id,
                    Approval.agent_version_id == claimed.agent_version_id,
                    Approval.logical_action_id == claimed.logical_action_id,
                    Approval.tool_revision_id == claimed.tool_revision_id,
                    Approval.canonical_args_hash == claimed.canonical_args_hash,
                    Approval.idempotency_key == claimed.idempotency_key,
                    Approval.claimed_at == claimed.claimed_at,
                    Approval.execution_attempt_count == claimed.execution_attempt_count,
                    Approval.executed_at.is_(None),
                    Approval.decision_status == ApprovalDecisionStatus.APPROVED,
                    Approval.execution_status == ApprovalExecutionStatus.CLAIMED,
                    Approval.dispatch_started_at.is_(None),
                )
                .with_for_update()
            )
            if (
                row is None
                or row.dispatch_started_at is not None
                or row.idempotency_key != row.logical_action_id
                or getattr(row, "safe_result", None) is not None
                or getattr(row, "failure_code", None) is not None
                or row.tool_identity != claimed.tool_identity
                or canonical_json_hash(row.canonical_arguments) != row.canonical_args_hash
                or canonical_json_hash(claimed.canonical_arguments) != row.canonical_args_hash
            ):
                return False
            now = datetime.now(UTC)
            if not owns_execution(run, owner, now):
                return False
            if run.status == "CANCEL_REQUESTED" or (access_revoked and run.status == "RUNNING"):
                stamp = await action_time(session)
                if not owns_execution(run, owner, datetime.now(UTC)):
                    return False
                _retire_undispatched(row, stamp)
                await session.commit()
                return False
            if (
                run.status != "RUNNING"
                or has_unknown_delegation(run)
                or await _dispatch_blocked(session, workspace_id, run_id)
            ):
                return False
            now = datetime.now(UTC)
            if not owns_execution(run, owner, now):
                return False
            if consume:
                # Preflight and transport handshakes can outlive a grant. Lock
                # the actor's current grants until the dispatch permit commits.
                allowed = await _write_granted(session, context, row)
                stamp = await action_time(session)
                now = datetime.now(UTC)
                if not owns_execution(run, owner, now):
                    return False
                if not allowed:
                    _retire_undispatched(row, stamp)
                    await session.commit()
                    return False
                row.dispatch_started_at = stamp
                await session.commit()
            return True

    async def complete_execution(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        *,
        status: ApprovalExecutionStatus,
        safe_result: dict[str, Any] | None = None,
        failure_code: str | None = None,
        safe_failure_message: str | None = None,
    ) -> Approval:
        if status not in {
            ApprovalExecutionStatus.SUCCEEDED,
            ApprovalExecutionStatus.FAILED,
            ApprovalExecutionStatus.UNKNOWN_OUTCOME,
        }:
            raise AgentHubError("INVALID_EXECUTION_STATUS", "The execution result is invalid.", 422)
        async with self.session_factory() as session:
            workspace_id = _workspace_uuid(context)
            run = await _lock_action_run(session, workspace_id, approval_id)
            if run is None:
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            approval = await session.scalar(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.run_id == run.id,
                    Approval.id == approval_id,
                )
                .with_for_update()
            )
            if approval is None:
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            if approval.execution_status in {
                ApprovalExecutionStatus.SUCCEEDED,
                ApprovalExecutionStatus.FAILED,
                ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
            }:
                return approval
            if (
                not _has_claim_evidence(run, approval, workspace_id)
                or approval.execution_status != ApprovalExecutionStatus.CLAIMED
                or approval.executed_at is not None
            ):
                raise AgentHubError("ACTION_NOT_CLAIMED", "Invalid action claim.", 409)
            claim = current_action_claim()
            if claim is None:
                # A detached recovery report may flag uncertainty only. It
                # cannot acknowledge success, prove failure or authorize a send.
                if status != ApprovalExecutionStatus.UNKNOWN_OUTCOME or run.status not in {
                    "RUNNING",
                    "WAITING_APPROVAL",
                    "CANCEL_REQUESTED",
                }:
                    raise AgentHubError("ACTION_OWNER_MISMATCH", "Missing action owner.", 409)
            elif (
                claim[0] != run.id
                or claim[2] != approval.logical_action_id
                or run.status not in {"RUNNING", "CANCEL_REQUESTED"}
                or not owns_execution(run, claim[1], datetime.now(UTC))
            ):
                raise AgentHubError("ACTION_OWNER_MISMATCH", "Invalid action owner.", 409)
            if approval.dispatch_started_at is not None:
                if failure_code in {"ACTION_NOT_DISPATCHED", "ACTION_SIMULATED"}:
                    raise AgentHubError(
                        "ACTION_ALREADY_DISPATCHED", "Dispatch can no longer be excluded.", 409
                    )
            elif status == ApprovalExecutionStatus.SUCCEEDED:
                # Derive READ from the published revision, never from a caller
                # flag, tool name, evaluation origin or result payload.
                definition = await PublishedToolResolver(session).resolve(
                    workspace_id=workspace_id,
                    agent_version_id=run.agent_version_id,
                    tool_identity=approval.tool_identity,
                )
                if (
                    definition.revision_id != approval.tool_revision_id
                    or definition.effect is not ToolEffect.READ
                ):
                    raise AgentHubError(
                        "ACTION_NOT_DISPATCHED", "Missing write dispatch permit.", 409
                    )
            now = await action_time(session)
            if claim is not None and not owns_execution(run, claim[1], datetime.now(UTC)):
                raise AgentHubError("ACTION_OWNER_MISMATCH", "Expired action owner.", 409)
            approval.execution_status = status.value
            approval.safe_result = safe_result
            approval.failure_code = failure_code
            approval.safe_failure_message = safe_failure_message
            approval.executed_at = now
            await session.commit()
            await session.refresh(approval)
            return approval

    async def reconcile(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        *,
        conclusion: ApprovalExecutionStatus,
        receipt: Mapping[str, Any] | None = None,
        note: str | None = None,
        manual: bool = False,
        receipt_connector: ReceiptConnector | None = None,
    ) -> Approval:
        """Record a verified receipt or an explicit human declaration for an action."""
        if RECONCILE_ACTION not in context.permissions:
            raise AgentHubError(
                "FORBIDDEN", "You do not have permission to reconcile approvals.", 403
            )
        if conclusion not in {
            ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
        }:
            raise AgentHubError(
                "INVALID_RECONCILE_CONCLUSION", "The reconciliation conclusion is invalid.", 422
            )
        workspace_id = _workspace_uuid(context)
        user_id = _user_uuid(context)
        note = (note or "").strip()[:500] or None
        evidence = None
        adaptive = not manual and self._adaptive_ticket_workspace(workspace_id)
        paired = adaptive and self._paired_ticket_workspace(workspace_id)
        identity: _PairedIdentity | None = None
        if not manual:
            details = await self._receipt_query_details(context, approval_id)
            if paired:
                if len(details) != 5:
                    raise AgentHubError("ACTION_CLAIM_CHANGED", "Action claim changed.", 409)
                identity = details[4]
            if details[0] == ApprovalExecutionStatus.UNKNOWN_OUTCOME:
                # Both GET and the automatic declaration must use the same verifier.
                # Remote I/O takes place outside the Run and Approval row locks.
                evidence = await self._external_evidence(
                    context, approval_id, details, receipt_connector
                )
        async with self.session_factory() as session:
            # Match reconciliation/cancellation lock order: Run, then Approval.
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id
                    == select(Approval.run_id)
                    .where(
                        Approval.workspace_id == workspace_id,
                        Approval.id == approval_id,
                    )
                    .scalar_subquery(),
                )
                .with_for_update()
            )
            approval = await session.scalar(
                select(Approval)
                .where(
                    Approval.workspace_id == workspace_id,
                    Approval.id == approval_id,
                    _production_approval(),
                )
                .with_for_update()
            )
            if approval is None:
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            if paired:
                grants = await locked_actor_permissions(session, context)
                if not {WORKSPACE_READ, RECONCILE_ACTION} <= grants:
                    raise AgentHubError("FORBIDDEN", "Approval access is required.", 403)
                if (
                    _user_uuid(context) != user_id
                    or identity != _paired_identity(user_id, approval)
                ):
                    raise AgentHubError("ACTION_CLAIM_CHANGED", "Action claim changed.", 409)
            else:
                await self._require_locked_reconcile_permission(context, session)
            current = ApprovalExecutionStatus(approval.execution_status)
            if current in {
                ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
            }:
                if current == conclusion:
                    # The first declaration may have committed before the graph
                    # released ownership. Retry only the Run transition under
                    # the same locks, preserving the original evidence and audit.
                    if run is not None and run.status == "NEEDS_ATTENTION":
                        now = await session.scalar(select(func.clock_timestamp()))
                        if await _close_reconciled_run(session, run, now):
                            await append_run_terminal_event(
                                session, run, request_id=context.request_id
                            )
                            await session.commit()
                            await session.refresh(approval)
                    return approval
                raise AgentHubError(
                    "APPROVAL_ALREADY_RECONCILED",
                    "This approval was already reconciled with a different conclusion.",
                    409,
                )
            try:
                transition_execution(current, conclusion)
            except ApprovalTransitionError:
                raise AgentHubError(
                    "APPROVAL_NOT_RECONCILABLE",
                    "Only an UNKNOWN_OUTCOME approval can be reconciled.",
                    409,
                ) from None
            if run is None or not _has_claim_evidence(run, approval, workspace_id):
                raise AgentHubError("ACTION_NOT_CLAIMED", "Invalid action claim.", 409)
            if adaptive and (
                run.status != "NEEDS_ATTENTION"
                or approval.tool_identity != "create_ticket"
                or approval.dispatch_started_at is None
            ):
                raise AgentHubError("ACTION_CLAIM_CHANGED", "Action claim changed.", 409)
            if manual:
                if note is None:
                    raise AgentHubError(
                        "RECONCILE_MANUAL_NOTE_REQUIRED",
                        "Describe the basis of the declaration.",
                        422,
                    )
                try:
                    receipt_hash = canonical_json_hash(dict(receipt)) if receipt else None
                except (TypeError, ValueError) as exc:
                    raise AgentHubError(
                        "INVALID_RECONCILE_RECEIPT", "Invalid receipt data.", 422
                    ) from exc
                evidence_metadata = {"source": "manual", "receipt_sha256": receipt_hash}
            else:
                if (
                    evidence is None
                    or (paired and evidence.source != "https-ledger")
                    or evidence.logical_action_id != approval.logical_action_id
                    or evidence.idempotency_key != approval.idempotency_key
                    or evidence.verified_conclusion is None
                ):
                    raise AgentHubError(
                        "RECONCILE_RECEIPT_UNVERIFIED",
                        "No verified receipt is available for this action.",
                        409,
                    )
                if evidence.verified_conclusion != conclusion:
                    raise AgentHubError(
                        "RECONCILE_RECEIPT_CONFLICT",
                        "The receipt contradicts the requested conclusion.",
                        409,
                    )
                evidence_metadata = {
                    "source": evidence.source,
                    "retrieved_at": evidence.retrieved_at,
                    "external_status": evidence.external_status,
                    "receipt_sha256": canonical_json_hash(evidence.receipt),
                }
            evidence_metadata["evidence_kind"] = (
                "MANUAL_DECLARATION" if manual else "VERIFIED_RECEIPT"
            )
            now = await session.scalar(select(func.clock_timestamp()))
            previous_execution = {
                "status": current.value,
                "failure_code": approval.failure_code,
                "executed_at": approval.executed_at.isoformat() if approval.executed_at else None,
            }
            approval.execution_status = conclusion.value
            approval.failure_code = (
                "CONFIRMED_NOT_EXECUTED"
                if conclusion == ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED
                else None
            )
            approval.safe_failure_message = None
            merged = dict(approval.safe_result or {})
            merged["reconciliation"] = {
                "logical_action_id": approval.logical_action_id,
                "conclusion": conclusion.value,
                "reconciled_by": str(user_id),
                "note": note,
                "reconciled_at": now.isoformat(),
                "previous_execution": previous_execution,
                **evidence_metadata,
            }
            approval.safe_result = merged
            previous_run = _run_audit_state(run)
            if run is not None and await _close_reconciled_run(session, run, now):
                await append_run_terminal_event(session, run, request_id=context.request_id)
            append_audit(
                session,
                action="approval.reconcile",
                resource_type="approval",
                resource_id=str(approval.id),
                request_id=context.request_id,
                actor_user_id=user_id,
                organization_id=_organization_uuid(context),
                workspace_id=workspace_id,
                safe_metadata={
                    "approval_id": str(approval.id),
                    "logical_action_id": approval.logical_action_id,
                    "conclusion": conclusion.value,
                    "reconciled_by": str(user_id),
                    "reconciled_at": now.isoformat(),
                    "previous_execution": previous_execution,
                    "previous_run": previous_run,
                    "run": _run_audit_state(run),
                    **evidence_metadata,
                },
            )
            await session.commit()
            await session.refresh(approval)
            return approval

    async def query_external_receipt(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        *,
        receipt_connector: ReceiptConnector | None = None,
    ) -> ReceiptEvidence:
        """Read evidence without holding membership locks over remote I/O."""

        details = await self._receipt_query_details(context, approval_id)
        return await self._external_evidence(context, approval_id, details, receipt_connector)

    def _adaptive_ticket_workspace(self, workspace_id: UUID) -> bool:
        return (
            self.settings is not None and workspace_id in self.settings.adaptive_ticket_workspaces
        )

    def _paired_ticket_workspace(self, workspace_id: UUID) -> bool:
        return self._adaptive_ticket_workspace(workspace_id) and workspace_id in getattr(
            self.settings, "paired_ticket_workspaces", frozenset()
        )

    async def _external_evidence(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        details: _ReceiptDetails | _PairedDetails,
        receipt_connector: ReceiptConnector | None,
    ) -> ReceiptEvidence:
        status, workspace_id, logical_action_id, idempotency_key = details[:4]
        if (
            status == ApprovalExecutionStatus.UNKNOWN_OUTCOME
            and self._adaptive_ticket_workspace(workspace_id)
        ):

            async def permitted() -> bool:
                return await self._ticket_claim_current(context, approval_id, details)

            verify = verify_ticket_adaptive
            if self._paired_ticket_workspace(workspace_id):
                verify = partial(
                    verify_ticket_adaptive, schedule="paired", max_reads=3, timeout_ms=1000
                )
            probe = await verify(
                receipt_connector,
                workspace_id=workspace_id,
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
                permitted=permitted,
            )
            if probe.evidence is not None:
                return probe.evidence
            # Do not wait for another DB lock if the budget expired during authorization.
            if probe.reason == "deadline":
                raise AgentHubError("RECEIPT_LOOKUP_TIMEOUT", "Receipt lookup timed out.", 504)
            if probe.reason == "denied":
                raise AgentHubError("ACTION_CLAIM_CHANGED", "Action claim changed.", 409)
            # The last completed probe already revalidated access under shared locks.
            return await query_action_receipt(
                None,
                workspace_id=workspace_id,
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
            )
        evidence = await query_action_receipt(
            receipt_connector,
            workspace_id=workspace_id,
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
        )
        async with self.session_factory() as session:
            await self._require_locked_reconcile_permission(context, session)
        return evidence

    async def _ticket_claim_current(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
        details: _ReceiptDetails | _PairedDetails,
    ) -> bool:
        """Short shared locks, in reconciliation order. No remote I/O here."""
        _, workspace_id, action, key = details[:4]
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.is_evaluation.is_(False),
                    AgentRun.id
                    == select(Approval.run_id)
                    .where(Approval.workspace_id == workspace_id, Approval.id == approval_id)
                    .scalar_subquery(),
                )
                .with_for_update(read=True)
            )
            row = await session.scalar(
                select(Approval)
                .where(Approval.workspace_id == workspace_id, Approval.id == approval_id)
                .with_for_update(read=True)
            )
            permissions = await locked_actor_permissions(session, context)
            if not {WORKSPACE_READ, RECONCILE_ACTION} <= permissions:
                raise AgentHubError("FORBIDDEN", "Approval access is required.", 403)
            return (
                run is not None
                and run.status == "NEEDS_ATTENTION"
                and row is not None
                and row.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME
                and row.tool_identity == "create_ticket"
                and (
                    len(details) == 4
                    or details[4] == _paired_identity(_user_uuid(context), row)
                )
                and row.logical_action_id == action
                and row.idempotency_key == key
                and row.dispatch_started_at is not None
                and _has_claim_evidence(run, row, workspace_id)
            )

    async def _receipt_query_details(
        self,
        context: WorkspaceExecutionContext,
        approval_id: UUID,
    ) -> _ReceiptDetails | _PairedDetails:
        if "workspace_read" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        if RECONCILE_ACTION not in context.permissions:
            raise AgentHubError(
                "FORBIDDEN", "You do not have permission to reconcile approvals.", 403
            )
        workspace_id = _workspace_uuid(context)
        actor = _user_uuid(context) if self._paired_ticket_workspace(workspace_id) else None
        async with self.session_factory() as session:
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == workspace_id,
                    Approval.id == approval_id,
                    _production_approval(),
                )
            )
            if approval is None:
                raise AgentHubError("APPROVAL_NOT_FOUND", "The approval was not found.", 404)
            await self._require_locked_reconcile_permission(context, session)
            details: _ReceiptDetails = (
                ApprovalExecutionStatus(approval.execution_status),
                approval.workspace_id,
                approval.logical_action_id,
                approval.idempotency_key,
            )
            if actor is not None:
                return (*details, _paired_identity(actor, approval))
            return details

    @staticmethod
    async def _require_locked_reconcile_permission(
        context: WorkspaceExecutionContext,
        session: AsyncSession,
    ) -> None:
        current_permissions = await locked_actor_permissions(session, context)
        if RECONCILE_ACTION not in current_permissions:
            raise AgentHubError(
                "FORBIDDEN", "You do not have permission to reconcile approvals.", 403
            )

    async def cancel_pending_for_run(self, context: WorkspaceExecutionContext, run_id: UUID) -> int:
        """Cancel pending approvals without touching an already-approved execution."""

        async with self.session_factory() as session:
            count = await cancel_pending_in_session(session, context, run_id)
            await session.commit()
            return count


def _matches_action(run: AgentRun, row: Approval, workspace_id: UUID) -> bool:
    return (
        row.workspace_id == run.workspace_id == workspace_id
        and row.run_id == run.id
        and row.agent_version_id == run.agent_version_id
        and row.requested_by == run.created_by
        and row.decision_status == ApprovalDecisionStatus.APPROVED
        and bool(row.logical_action_id)
        and row.idempotency_key == row.logical_action_id
        and canonical_json_hash(row.canonical_arguments) == row.canonical_args_hash
    )


def _has_claim_evidence(run: AgentRun, row: Approval, workspace_id: UUID) -> bool:
    return (
        _matches_action(run, row, workspace_id)
        and row.execution_attempt_count == 1
        and row.claimed_at is not None
        and (row.dispatch_started_at is None or row.dispatch_started_at >= row.claimed_at)
    )


async def complete_local_write(
    session: AsyncSession,
    run: AgentRun,
    row: Approval,
    *,
    owner: str | None,
    result: dict[str, Any],
) -> None:
    """Persist a local write's receipt in its transaction, with Run and Approval locked."""
    stamp = await action_time(session)
    if (
        run.status not in {"RUNNING", "CANCEL_REQUESTED"}
        or not owns_execution(run, owner, datetime.now(UTC))
        or row.execution_status != ApprovalExecutionStatus.CLAIMED
        or not _has_claim_evidence(run, row, run.workspace_id)
        or row.dispatch_started_at is None
        or row.dispatch_started_at > stamp
        or row.executed_at is not None
        or row.failure_code is not None
        or row.safe_result is not None
    ):
        raise ValueError("LOCAL_WRITE_CLAIM_INVALID")
    row.execution_status = ApprovalExecutionStatus.SUCCEEDED.value
    row.executed_at = stamp
    row.safe_result = dict(result)
    row.safe_failure_message = None


async def _require_proposal_owner(session: AsyncSession, run: AgentRun, owner: str | None) -> None:
    if (
        run.status != "RUNNING"
        or not owner
        or not owns_execution(run, owner, await session.scalar(select(func.clock_timestamp())))
    ):
        raise AgentHubError("RUN_EXECUTION_LEASE_LOST", "Run ownership was lost.", 409)


def _retire_undispatched(row: Approval, now: datetime) -> None:
    row.execution_status = ApprovalExecutionStatus.FAILED
    row.failure_code = "ACTION_NOT_DISPATCHED"
    row.safe_failure_message = "The action stopped before dispatch."
    row.executed_at = now


async def _write_granted(
    session: AsyncSession, context: WorkspaceExecutionContext, row: Approval
) -> bool:
    required = {WORKSPACE_READ, "agent_run", "tool_run", RUN_ACTION}
    if row.decision_source == "DELEGATED":
        required.add(APPROVE_ACTION)
    try:
        return required <= await locked_actor_permissions(session, context)
    except AgentHubError as exc:
        if exc.code != "FORBIDDEN":
            raise
        return False


async def _dispatch_blocked(session: AsyncSession, workspace_id: UUID, run_id: UUID) -> bool:
    # Reconciliation can commit before the original owner releases the Run.
    # A declaration resolves one action but cannot restart sibling dispatch.
    blocker = await session.scalar(
        select(Approval.id)
        .where(
            Approval.workspace_id == workspace_id,
            Approval.run_id == run_id,
            Approval.execution_status.in_(MANUAL_OUTCOMES | {"UNKNOWN_OUTCOME"}),
        )
        .limit(1)
    )
    return blocker is not None


def _can_claim(run: AgentRun, claim: tuple[UUID, str | None, str] | None) -> bool:
    if claim is None:
        # Direct reservation is not authority to dispatch or report success.
        return run.execution_owner is None and run.execution_lease_expires_at is None
    return (
        run.status == "RUNNING"
        and claim[0] == run.id
        and owns_execution(run, claim[1], datetime.now(UTC))
    )


async def _lock_action_run(
    session: AsyncSession, workspace_id: UUID, approval_id: UUID
) -> AgentRun | None:
    return await session.scalar(
        select(AgentRun)
        .options(undefer(AgentRun.subtask_checkpoints))
        .join(Approval, Approval.run_id == AgentRun.id)
        .where(
            AgentRun.workspace_id == workspace_id,
            Approval.workspace_id == workspace_id,
            Approval.id == approval_id,
            Approval.agent_version_id == AgentRun.agent_version_id,
            Approval.requested_by == AgentRun.created_by,
        )
        .with_for_update(of=AgentRun)
    )


async def _close_reconciled_run(
    session: AsyncSession,
    run: AgentRun,
    now: datetime,
    *,
    locked_approvals: list[Approval] | None = None,
) -> bool:
    """Return whether the caller must persist a new Run boundary and its event."""
    if (
        run.status != "NEEDS_ATTENTION"
        or run.failure_code
        not in {
            "ACTION_RECONCILIATION_REQUIRED",
            "ACTION_OUTCOME_UNKNOWN",
            "UNKNOWN_OUTCOME",
            "RUN_EXECUTION_LEASE_EXPIRED",
        }
        or run.execution_owner is not None
        or run.resume_pending
    ):
        return False

    approvals = locked_approvals
    if approvals is None:
        approvals = list(
            await session.scalars(
                select(Approval)
                .where(Approval.workspace_id == run.workspace_id, Approval.run_id == run.id)
                .order_by(Approval.id)
                .with_for_update()
            )
        )
    outcomes = {action.execution_status for action in approvals}
    if not outcomes & MANUAL_OUTCOMES:
        return False
    if any(
        action.decision_status == ApprovalDecisionStatus.PENDING
        or action.execution_status
        in {ApprovalExecutionStatus.CLAIMED, ApprovalExecutionStatus.UNKNOWN_OUTCOME}
        or (
            action.decision_status == ApprovalDecisionStatus.APPROVED
            and action.execution_status == ApprovalExecutionStatus.NOT_STARTED
        )
        for action in approvals
    ):
        return False

    verified = True
    for action in approvals:
        if action.execution_status not in MANUAL_OUTCOMES:
            continue
        # Legacy confirmations may have no payload. A recorded declaration
        # must still bind to the locked claim on every replay.
        result = getattr(action, "safe_result", None)
        if result is None:
            verified = False
            continue
        evidence = result.get("reconciliation") if isinstance(result, Mapping) else None
        if (
            not isinstance(evidence, Mapping)
            or evidence.get("conclusion") != action.execution_status
            or evidence.get("logical_action_id") != action.logical_action_id
            or not _has_claim_evidence(run, action, run.workspace_id)
        ):
            return False
        if evidence.get("evidence_kind") not in {"MANUAL_DECLARATION", "VERIFIED_RECEIPT"}:
            verified = False
        # Interrupted claims with no execution timestamp get an independent
        # locked pass by Beat before closing a Run with no graph output.
        if locked_approvals is None and action.executed_at is None:
            verified = False

    if has_unknown_delegation(run):
        # A legacy attention state may still lack its first terminal event.
        # Never replace an existing boundary while the child is unresolved.
        if run.completed_at is not None:
            return False
        terminal = await session.scalar(
            select(AgentRunEvent.id)
            .where(
                AgentRunEvent.workspace_id == run.workspace_id,
                AgentRunEvent.agent_run_id == run.id,
                AgentRunEvent.event_type.in_(
                    (
                        AgentEventType.RUN_FAILED,
                        AgentEventType.RUN_COMPLETED,
                        AgentEventType.RUN_CANCELLED,
                    )
                ),
            )
            .limit(1)
        )
        if terminal is not None:
            return False
        mark_terminal(run, "NEEDS_ATTENTION", "UNKNOWN_OUTCOME", now)
        return True

    if ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED in outcomes:
        failure_code = "CONFIRMED_NOT_EXECUTED"
    elif (
        run.failure_code != "RUN_EXECUTION_LEASE_EXPIRED"
        and isinstance(run.final_output, str)
        and run.final_output.strip()
        and run.waiting_approval_id is None
        and ApprovalExecutionStatus.FAILED not in outcomes
    ):
        failure_code = None
    elif verified and run.waiting_approval_id is None:
        # A confirmed write is not a model answer. Close the interrupted graph
        # without inventing output, resuming it or authorizing another send.
        failure_code = "ACTION_CONFIRMED_RUN_INCOMPLETE"
    else:
        # Action completion alone cannot reconstruct the graph's final output.
        return False

    # An action receipt cannot settle provider usage. Read without taking ledger
    # locks under the Run/Approval locks. A later pass can see a committed bill.
    unresolved = await session.scalar(
        select(RunBudgetAttempt.id)
        .where(
            RunBudgetAttempt.workspace_id == run.workspace_id,
            RunBudgetAttempt.run_id == run.id,
            RunBudgetAttempt.status == "UNKNOWN_OUTCOME",
        )
        .limit(1)
    )
    if unresolved is not None:
        return False

    mark_terminal(run, "SUCCEEDED" if failure_code is None else "FAILED", failure_code, now)
    if run.status == "FAILED":
        run.final_output = None
    run.event_log_complete = False
    return run.status != "NEEDS_ATTENTION"


def _run_audit_state(run: AgentRun | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "status": run.status,
        "failure_code": run.failure_code,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


async def cancel_pending_in_session(
    session: AsyncSession, context: WorkspaceExecutionContext, run_id: UUID
) -> int:
    user_id = _user_uuid(context)
    result = await session.execute(
        update(Approval)
        .where(
            Approval.workspace_id == _workspace_uuid(context),
            Approval.run_id == run_id,
            Approval.decision_status == ApprovalDecisionStatus.PENDING,
        )
        .values(
            decision_status=ApprovalDecisionStatus.CANCELLED,
            decided_by=user_id,
            decided_at=datetime.now(UTC),
        )
    )
    return result.rowcount


def _workspace_uuid(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.workspace_id)
    except (TypeError, ValueError) as exc:
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from exc


def _user_uuid(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(str(context.user_id))
    except (TypeError, ValueError) as exc:
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from exc


def _organization_uuid(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.organization.organization_id)
    except (TypeError, ValueError) as exc:
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from exc


__all__ = ["ApprovalService"]
