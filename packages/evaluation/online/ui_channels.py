"""Dynamic UI is a subset of Coach. Count terminal server receipts, never page views."""

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.agent_runtime.models import AgentRun, AgentRunEvent, AgentVersion, RunStep
from packages.core.interactive import PRESENTATION_STATUSES
from packages.evaluation.online.terminal import _candidates
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import AgentThread, ThreadTurn


def _receipts(workspace_id: UUID, start: datetime, end: datetime):
    run, turn, binding = AgentRun, ThreadTurn, CoachBinding
    step, other = aliased(RunStep), aliased(ThreadTurn)
    # A stale receipt cannot qualify a later unmarked attempt. Match the
    # status endpoint's last-MODEL order before looking at any metadata.
    last = (
        select(RunStep.id)
        .where(
            RunStep.workspace_id == run.workspace_id,
            RunStep.agent_run_id == run.id,
            RunStep.kind == "MODEL",
        )
        .order_by(RunStep.sequence_number.desc())
        .limit(1)
        .correlate(run)
        .scalar_subquery()
    )
    last_event = (
        select(AgentRunEvent.event_type)
        .where(
            AgentRunEvent.workspace_id == run.workspace_id,
            AgentRunEvent.agent_run_id == run.id,
        )
        .order_by(AgentRunEvent.sequence.desc())
        .limit(1)
        .correlate(run)
        .scalar_subquery()
    )
    ambiguous = (
        select(other.id)
        .where(
            other.workspace_id == run.workspace_id,
            other.agent_run_id == run.id,
            other.id != turn.id,
        )
        .correlate(run, turn)
        .exists()
    )
    linked = and_(
        binding.actor_id == run.created_by,
        binding.agent_id == AgentThread.agent_id,
        AgentThread.created_by == run.created_by,
        AgentVersion.agent_id == binding.agent_id,
        AgentVersion.resolved_spec_hash == run.resolved_spec_hash,
        turn.agent_version_id == run.agent_version_id,
        turn.agent_run_id == run.id,
        turn.thread_id == run.thread_id,
        turn.user_input == run.input_text,
        turn.legacy_recovery_required.is_(False),
        CoachRequest.thread_id == run.thread_id,
        ~ambiguous,
    )
    # Compare the input in SQL. No prompt, answer, component, identifier or
    # client state leaves the database. The view-presence bit is not proof
    # of schema validity, an authorized GET, or a browser render.
    metadata = step.safe_metadata
    return (
        select(
            linked,
            binding.revoked_at.is_not(None),
            run.status,
            last_event,
            run.final_output.is_not(None),
            run.tool_call_count,
            step.status,
            metadata["tool_count"].as_string(),
            metadata["presentation_v1"].as_string(),
            metadata["ui_status_v1"].as_string(),
            metadata["ui_delivery"].as_string(),
            step.coach_view.is_not(None),
        )
        .select_from(run)
        .outerjoin(step, step.id == last)
        .outerjoin(
            binding,
            and_(
                binding.workspace_id == run.workspace_id,
                binding.thread_id == run.thread_id,
            ),
        )
        .outerjoin(
            AgentThread,
            and_(
                AgentThread.workspace_id == run.workspace_id,
                AgentThread.id == run.thread_id,
            ),
        )
        .outerjoin(
            AgentVersion,
            and_(
                AgentVersion.workspace_id == run.workspace_id,
                AgentVersion.id == run.agent_version_id,
            ),
        )
        .outerjoin(
            turn,
            and_(
                turn.workspace_id == run.workspace_id,
                turn.id == run.thread_turn_id,
            ),
        )
        .outerjoin(
            CoachRequest,
            and_(
                CoachRequest.workspace_id == run.workspace_id,
                CoachRequest.thread_id == run.thread_id,
                CoachRequest.client_token == turn.client_token,
            ),
        )
        .where(
            # Pending reconciliation stays visible as a non-judgeable outcome.
            *_candidates(workspace_id, include_attention=True),
            run.completed_at >= start,
            run.completed_at < end,
            binding.thread_id.is_not(None)
            | CoachRequest.thread_id.is_not(None)
            | metadata["ui_status_v1"].as_string().is_not(None)
            | metadata["ui_delivery"].as_string().is_not(None)
            | step.coach_view.is_not(None),
        )
    )


async def ui_channels(
    session: AsyncSession, *, workspace_id: UUID, start: datetime, end: datetime
) -> dict:
    """Authorized workspace, [start, end). No UI request inferred from plain text."""
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("Expected an ordered timezone-aware window")
    stmt = _receipts(workspace_id, start.astimezone(UTC), end.astimezone(UTC))
    c = Counter()
    for (
        linked,
        revoked,
        status,
        event,
        final,
        tools,
        step,
        proposals,
        label,
        outcome,
        reason,
        view,
    ) in await session.execute(stmt.execution_options(autoflush=False)):
        if outcome is None and reason is None and not view:
            if linked and not revoked and label is None:
                c["coach_without_ui_receipt"] += 1
            continue
        if not linked or revoked:
            c["revoked" if revoked else "unlinked"] += 1
            continue
        if outcome == "not_requested":
            c["not_requested"] += 1
            continue
        if outcome not in PRESENTATION_STATUSES:
            c["missing_status"] += 1
            continue
        c["eligible"] += 1
        c["dispatched"] += int(step is not None)
        terminal = {
            "SUCCEEDED": "run.completed",
            "CANCELLED": "run.cancelled",
            "FAILED": "run.failed",
            "NEEDS_ATTENTION": "run.failed",
        }
        if event != terminal.get(status) or (status == "SUCCEEDED" and step != "SUCCEEDED"):
            c["lost"] += 1
        elif status == "CANCELLED":
            c["cancelled"] += 1
        elif status == "NEEDS_ATTENTION":
            c["needs_attention"] += 1
        elif status == "FAILED":
            c["failed"] += 1
        elif not final or tools != 0 or proposals not in (None, "0", 0) or label is not None:
            c["inconsistent"] += 1
        elif (outcome == "delivered") != view or (
            reason is not None and (reason in ("accepted", "literal", "visible_table")) != view
        ):
            c["inconsistent"] += 1
        else:
            c["judgeable"] += 1
            c[outcome] += 1
    fields = (
        "eligible",
        "needs_attention",
        "dispatched",
        "cancelled",
        "lost",
        "failed",
        "judgeable",
        "inconsistent",
        "revoked",
        "unlinked",
        "missing_status",
        "coach_without_ui_receipt",
        "not_requested",
        "unsupported",
        "planned_missing",
        "invalid",
        "delivered",
    )
    return {
        "channel": "ui",
        "basis": "last_model_server_receipt",
        **{key: c[key] for key in fields},
        # Census of explicit UI receipts. Dispatch and loss refer only to
        # the application MODEL step and terminal event, as for Coach.
        "sampled": c["eligible"],
        "evaluation_sampled": None,
        "evaluation_dispatched": None,
        "browser_lost": None,
        "browser_rendered": None,
        "human_labels": None,
        "simulated_labels": None,
    }
