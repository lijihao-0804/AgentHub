"""Read-only terminal cohorts for an already authorized workspace session.

Ordinary dispatch is a lower bound from worker receipts, including sweep repairs.
There is no durable broker-send log. Coach uses a terminal census, not the
ordinary sampling policy. Its MODEL step and stream terminal certify runtime
observability, never client display, semantic correctness or a human vote.
Windows select completed runs, not receipt creation time. Missing receipts
mean unaccounted for at read time, not proof of non-execution.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.agent_runtime.models import AgentRun as Run
from packages.agent_runtime.models import AgentRunEvent as Event
from packages.agent_runtime.models import AgentVersion, RunStep
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.sampling import inclusion_bucket
from packages.evaluation.online.scoring import REFERENCE_BASED_SCORERS, scorer_ids, valid_number
from packages.evaluation.online.terminal import _candidates, _eligible_runs
from packages.feedback.models import RunFeedback as Feedback
from packages.threads.coach_models import CoachBinding as Binding
from packages.threads.coach_requests import CoachRequest as Request
from packages.threads.models import AgentThread
from packages.threads.models import ThreadTurn as Turn


def _counts(**extra):
    return dict(eligible=0, sampled=0, dispatched=0, judgeable=0, lost=0, failed=0, **extra)


def _ordinary_counts(ids):
    return _counts(
        eligible_threads=0,
        sampled_threads=0,
        run_failed=0,
        scored=0,
        unfinished=0,
        mismatched=0,
        feedback=0,
        independent_review=0,
        available_by_scorer=dict.fromkeys(ids, 0),
    )


def _coach_counts():
    return _counts(unlinked=0, revoked=0, cancelled=0, needs_attention=0)


def _available(scores, name):
    if name in REFERENCE_BASED_SCORERS or not isinstance(scores, dict):
        return False
    entry = scores.get(name)
    if not isinstance(entry, dict) or entry.get("status") != "AVAILABLE":
        return False
    value = entry.get("value")
    return valid_number(value) and (name == "latency" or value in (0, 1))


def _ordinary_query(workspace_id, policy_id, start, end):
    from packages.feedback.online_inbox import PREFIX

    # Only the exact online inbox link is evidence of sample feedback.
    return (
        select(
            Run.thread_id,
            Run.status,
            Sample.id,
            Sample.thread_id.label("sample_thread"),
            Sample.included,
            Sample.inclusion_bucket,
            Sample.state,
            Sample.scores,
            Feedback.id.is_not(None).label("feedback"),
            and_(
                Feedback.reviewed_by != Feedback.created_by,
                Feedback.reviewed_at.is_not(None),
                Feedback.status.in_(("APPROVED", "REJECTED")),
            ).label("independent_review"),
        )
        .select_from(Run)
        .outerjoin(
            Sample,
            and_(
                Sample.workspace_id == workspace_id,
                Sample.policy_id == policy_id,
                Sample.source_run_id == Run.id,
            ),
        )
        .outerjoin(
            Feedback,
            and_(
                Feedback.workspace_id == workspace_id,
                Feedback.run_id == Run.id,
                Feedback.client_key == PREFIX + func.replace(cast(Sample.id, String), "-", ""),
                Feedback.created_by == Run.created_by,
                Feedback.agent_version_id == Run.agent_version_id,
                Feedback.turn_id.is_not_distinct_from(Run.thread_turn_id),
            ),
        )
        .where(*_eligible_runs(workspace_id), Run.completed_at >= start, Run.completed_at < end)
        .order_by(Run.thread_id)
    )


def _ordinary_row(out, row, workspace_id, policy, *, first_in_thread):
    out["eligible"] += 1
    out["run_failed"] += int(row.status == "FAILED")
    bucket = inclusion_bucket(
        salt=policy.salt, workspace_id=str(workspace_id), thread_id=str(row.thread_id)
    )
    included = bucket < policy.sample_rate_bps
    if first_in_thread:
        out["eligible_threads"] += 1
        out["sampled_threads"] += int(included)
    valid = row.id is not None and (
        row.included == included
        and row.inclusion_bucket == bucket
        and row.sample_thread in (str(row.thread_id), row.thread_id.hex)
    )
    if row.id is not None and not valid:
        out["mismatched"] += 1
    if not included:
        return
    out["sampled"] += 1
    if not valid:
        out["lost"] += 1
        return
    out["dispatched"] += 1
    if row.state == "FAILED":
        out["failed"] += 1
    elif row.state != "SCORED":
        out["unfinished"] += 1
    else:
        out["scored"] += 1
        out["feedback"] += int(row.feedback)
        out["independent_review"] += int(bool(row.independent_review))
        available = out["available_by_scorer"]
        usable = [name for name in available if _available(row.scores, name)]
        for name in usable:
            available[name] += 1
        out["judgeable"] += int(bool(usable))


def _coach_query(workspace_id, start, end):
    other = aliased(Turn)
    linked = (
        select(Turn.id)
        .join(
            Request,
            and_(
                Request.workspace_id == Turn.workspace_id,
                Request.thread_id == Turn.thread_id,
                Request.client_token == Turn.client_token,
            ),
        )
        .join(AgentThread, AgentThread.id == Turn.thread_id)
        .join(AgentVersion, AgentVersion.id == Turn.agent_version_id)
        .where(
            Turn.workspace_id == workspace_id,
            Turn.id == Run.thread_turn_id,
            Turn.agent_run_id == Run.id,
            Turn.thread_id == Run.thread_id,
            Turn.agent_version_id == Run.agent_version_id,
            Turn.legacy_recovery_required.is_(False),
            AgentThread.workspace_id == workspace_id,
            AgentThread.created_by == Binding.actor_id,
            Run.created_by == Binding.actor_id,
            AgentThread.agent_id == Binding.agent_id,
            AgentVersion.workspace_id == workspace_id,
            AgentVersion.agent_id == Binding.agent_id,
            AgentVersion.resolved_spec_hash == Run.resolved_spec_hash,
            ~select(other.id)
            .where(
                other.workspace_id == workspace_id,
                other.agent_run_id == Run.id,
                other.id != Run.thread_turn_id,
            )
            .correlate(Run)
            .exists(),
        )
        .correlate(Run, Binding)
        .exists()
    )
    last_model = (
        select(RunStep.status)
        .where(
            RunStep.workspace_id == workspace_id,
            RunStep.agent_run_id == Run.id,
            RunStep.kind == "MODEL",
        )
        .order_by(RunStep.sequence_number.desc())
        .limit(1)
        .scalar_subquery()
    )
    last_event = (
        select(Event.event_type)
        .where(Event.workspace_id == workspace_id, Event.agent_run_id == Run.id)
        .order_by(Event.sequence.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        select(
            Run.status,
            Binding.revoked_at.is_not(None).label("revoked"),
            linked.label("linked"),
            last_model.label("model"),
            last_event.label("event"),
        )
        .select_from(Run)
        .outerjoin(
            Binding, and_(Binding.workspace_id == workspace_id, Binding.thread_id == Run.thread_id)
        )
        .where(
            *_candidates(workspace_id),
            Run.completed_at >= start,
            Run.completed_at < end,
            or_(
                Binding.thread_id.is_not(None),
                select(Request.thread_id)
                .where(Request.workspace_id == workspace_id, Request.thread_id == Run.thread_id)
                .exists(),
                select(RunStep.id)
                .where(
                    RunStep.workspace_id == workspace_id,
                    RunStep.agent_run_id == Run.id,
                    RunStep.coach_view.is_not(None),
                )
                .exists(),
            ),
        )
    )


def _coach_row(out, row):
    if row.revoked:
        out["revoked"] += 1
        return
    if not row.linked:
        out["unlinked"] += 1
        return
    out["eligible"] += 1
    out["sampled"] += 1
    out["dispatched"] += int(row.model is not None)
    terminal = {
        "SUCCEEDED": "run.completed",
        "CANCELLED": "run.cancelled",
        "FAILED": "run.failed",
        "NEEDS_ATTENTION": "run.failed",
    }
    if row.event != terminal[row.status]:
        out["lost"] += 1
    elif row.status == "SUCCEEDED":
        out["judgeable" if row.model == "SUCCEEDED" else "lost"] += 1
    elif row.status == "FAILED":
        out["failed"] += 1
    elif row.status == "CANCELLED":
        out["cancelled"] += 1
    else:
        out["needs_attention"] += 1


async def online_coverage(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    policy_id: UUID | None,
    start: datetime,
    end: datetime,
) -> dict:
    """Count the independent Coach cohort and optionally a policy over [start, end).

    None skips all ordinary queries and returns ordinary=None. A supplied ID
    must resolve to an active policy in this workspace.

    Use a workspace-scoped repeatable-read transaction for a frozen comparison.
    No model calls, mutations, business text, identifiers or inferred expert labels.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("Invalid online coverage window")
    with session.no_autoflush:
        ordinary = None
        if policy_id is not None:
            if not isinstance(policy_id, UUID):
                raise ValueError("Active online policy required")
            policy = (
                await session.execute(
                    select(
                        Policy.salt, Policy.sample_rate_bps, Policy.published_at, Policy.scorers
                    ).where(
                        Policy.workspace_id == workspace_id,
                        Policy.id == policy_id,
                        Policy.status == "PUBLISHED",
                        Policy.sample_rate_bps.between(1, 10000),
                    )
                )
            ).one_or_none()
            if policy is None or not (ids := scorer_ids(policy.scorers)):
                raise ValueError("Active online policy required")
            ordinary = _ordinary_counts(ids)
            query = _ordinary_query(workspace_id, policy_id, max(start, policy.published_at), end)
            previous = None
            async for row in await session.stream(query.execution_options(yield_per=500)):
                _ordinary_row(
                    ordinary, row, workspace_id, policy, first_in_thread=row.thread_id != previous
                )
                previous = row.thread_id
        coach = _coach_counts()
        query = _coach_query(workspace_id, start, end)
        async for row in await session.stream(query.execution_options(yield_per=500)):
            _coach_row(coach, row)
        return {
            "ordinary": ordinary,
            "coach": coach,
            "basis": {
                "ordinary": "policy_bucket_and_sample_receipt_including_repair",
                "coach": "live_terminal_census_model_step_and_terminal_event",
                "lost": "missing_or_inconsistent_receipt_at_read",
                # Neither an automated scorer nor a second account proves a
                # vote by a domain expert. There is no linked ballot source.
                "simulated_expert_votes": None,
                "human_expert_votes": None,
            },
        }
