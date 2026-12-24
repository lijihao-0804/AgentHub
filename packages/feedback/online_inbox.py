"""Join existing online observations to feedback without replay or inference."""

from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.orm import aliased

from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.terminal import _active_policies, _eligible_runs
from packages.feedback.models import RunFeedback
from packages.threads.kinds import GENERAL
from packages.threads.models import AgentThread, ThreadTurn

PREFIX = "online-inbox:"
PERMISSIONS = {"workspace_read", "evaluation_read", "evaluation_manage"}


def actor(context, workspace_id: UUID) -> UUID:
    if (
        not context.user_id
        or context.workspace_id != str(workspace_id)
        or not PERMISSIONS.issubset(context.permissions)
        or context.execution_origin != "API"
    ):
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    try:
        user_id = UUID(context.user_id)
    except (ValueError, TypeError, AttributeError):
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403) from None
    if not user_id.int:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    return user_id


def _hex(column):
    return func.replace(cast(column, String), "-", "")


def _positive(sample, name):
    # Do not cast arbitrary historical JSON to a number.
    return cast(sample.scores[name]["value"].as_string(), String).in_(("1", "1.0"))


def safe_source(workspace_id):
    # A second policy may have omitted the detector. Veto across policies,
    # including after a late score, and screen the input used by DEV import.
    other = aliased(Sample)
    sensitive = (
        r"(?i)(sk-[a-z0-9_-]{12,}|bearer\s+[a-z0-9._~+/=-]{8,}|"
        r"eyj[a-z0-9_-]+\.[a-z0-9._-]+\.[a-z0-9_-]+|"
        r"(password|passwd|api[-_ ]?key|secret|token|密码|密钥)\s*[:=]|"
        r"-----begin [a-z ]*private key|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,})"
    )
    return (
        # This workflow has no independent permission to reuse personal
        # memory or re-authorize the sources of a frozen Wiki publication.
        cast(AgentRun.effective_wiki_publications, String) == "[]",
        cast(AgentRun.effective_memory_snapshot, String) == "{}",
        ~select(other.id)
        .where(
            other.workspace_id == workspace_id,
            other.source_run_id == AgentRun.id,
            _positive(other, "possible_secret"),
        )
        .exists(),
        ~AgentRun.input_text.regexp_match(sensitive),
        ~func.coalesce(AgentRun.final_output, "").regexp_match(sensitive),
    )


def _samples(workspace_id, user_id):
    return (
        select(
            Sample.id.label("sample_id"),
            Sample.policy_id,
            Sample.created_at,
            AgentRun.id.label("run_id"),
            AgentRun.status.label("run_status"),
            AgentRun.thread_turn_id,
        )
        .select_from(Sample)
        .join(Policy, Policy.id == Sample.policy_id)
        .join(AgentRun, AgentRun.id == Sample.source_run_id)
        .join(AgentThread, AgentThread.id == AgentRun.thread_id)
        .where(
            Sample.workspace_id == workspace_id,
            Sample.state == "SCORED",
            Sample.included.is_(True),
            Sample.inclusion_bucket.between(0, Policy.sample_rate_bps - 1),
            func.replace(Sample.thread_id, "-", "") == _hex(AgentThread.id),
            AgentThread.workspace_id == workspace_id,
            AgentThread.kind == GENERAL,
            AgentThread.created_by == user_id,
            AgentRun.created_by == user_id,
            or_(
                AgentRun.thread_turn_id.is_(None),
                select(ThreadTurn.id)
                .where(
                    ThreadTurn.workspace_id == workspace_id,
                    ThreadTurn.id == AgentRun.thread_turn_id,
                    ThreadTurn.thread_id == AgentRun.thread_id,
                    ThreadTurn.agent_run_id == AgentRun.id,
                    ThreadTurn.agent_version_id == AgentRun.agent_version_id,
                )
                .exists(),
            ),
            *_active_policies(workspace_id, AgentRun.completed_at),
            *_eligible_runs(workspace_id),
            *safe_source(workspace_id),
        )
    )


def visible_feedback(context, workspace_id):
    """Apply the same live source check through legacy list/review/import routes."""
    ordinary = and_(
        ~RunFeedback.client_key.startswith(PREFIX),
        or_(
            RunFeedback.corrected_answer.is_(None),
            RunFeedback.created_by == UUID(context.user_id),
        ),
    )
    if not PERMISSIONS.issubset(context.permissions) or context.execution_origin != "API":
        return ordinary
    user = actor(context, workspace_id)
    match = _samples(workspace_id, user).where(
        RunFeedback.client_key == PREFIX + _hex(Sample.id),
        RunFeedback.run_id == AgentRun.id,
        RunFeedback.agent_version_id == AgentRun.agent_version_id,
        RunFeedback.turn_id.is_not_distinct_from(AgentRun.thread_turn_id),
    )
    return or_(ordinary, and_(RunFeedback.created_by == user, match.exists()))


async def selected_sample(session, context, workspace_id, sample_id):
    query = (
        _samples(workspace_id, actor(context, workspace_id))
        .where(Sample.id == sample_id)
        .with_for_update(read=True)
    )
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise AgentHubError("ONLINE_SAMPLE_NOT_FOUND", "The online sample was not found.", 404)
    return row


async def list_inbox(session, context, workspace_id, *, group, limit, offset):
    user = actor(context, workspace_id)
    negative = aliased(RunFeedback)
    flags = {
        "RUN_FAILURE": or_(AgentRun.status == "FAILED", _positive(Sample, "run_failure")),
        "NEEDS_ATTENTION": AgentRun.status == "NEEDS_ATTENTION",
        "CANCELLED": AgentRun.status == "CANCELLED",
        "EMPTY_OUTPUT": _positive(Sample, "empty_output"),
        "SAFETY_VIOLATION": _positive(Sample, "safety_violation"),
        "REFUSAL": _positive(Sample, "refusal"),
        "NEGATIVE_FEEDBACK": select(negative.id)
        .where(
            negative.workspace_id == workspace_id,
            negative.run_id == AgentRun.id,
            negative.rating == -1,
            ~negative.client_key.startswith(PREFIX),
        )
        .exists(),
    }
    query = (
        _samples(workspace_id, user)
        .outerjoin(
            RunFeedback,
            and_(
                RunFeedback.workspace_id == workspace_id,
                RunFeedback.run_id == AgentRun.id,
                RunFeedback.created_by == user,
                RunFeedback.client_key == PREFIX + _hex(Sample.id),
            ),
        )
        .add_columns(
            RunFeedback.id.label("feedback_id"),
            RunFeedback.status.label("feedback_status"),
            RunFeedback.review_version,
            RunFeedback.imported_version_id,
            *(value.label(key) for key, value in flags.items()),
        )
    )
    if group != "all":
        query = query.where(func.coalesce(or_(*flags.values()), False) == (group == "risk"))
    rows = (
        (
            await session.execute(
                query.order_by(Sample.created_at.desc(), Sample.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
        .mappings()
        .all()
    )
    items = []
    for row in rows[:limit]:
        signals = [key for key in flags if row[key]]
        items.append(
            {
                "sample_id": row["sample_id"],
                "policy_id": row["policy_id"],
                "created_at": row["created_at"],
                "run_id": row["run_id"],
                "run_status": row["run_status"],
                "group": "risk" if signals else "ordinary",
                "signals": signals,
                "feedback_id": row["feedback_id"],
                "feedback_status": row["feedback_status"],
                "review_version": row["review_version"],
                "imported_version_id": row["imported_version_id"],
            }
        )
    return {"items": items, "has_more": len(rows) > limit}
