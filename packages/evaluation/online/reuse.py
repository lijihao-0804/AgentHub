"""Shared eligibility for import from ordinary traffic, including direct imports."""

from uuid import UUID

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import aliased

from packages.agent_runtime.models import AgentRun
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.terminal import public_origin
from packages.threads.models import AgentThread


def positive_score(sample, name):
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
            positive_score(other, "possible_secret"),
        )
        .exists(),
        ~AgentRun.input_text.regexp_match(sensitive),
        ~func.coalesce(AgentRun.final_output, "").regexp_match(sensitive),
    )


def importable_run(workspace_id: UUID, actor_id: UUID):
    # A manager may curate a shared dataset but may not repurpose another actor's text.
    return (
        *public_origin(workspace_id),
        *safe_source(workspace_id),
        AgentRun.created_by == actor_id,
        or_(
            AgentRun.thread_id.is_(None),
            select(AgentThread.id)
            .where(
                AgentThread.id == AgentRun.thread_id,
                AgentThread.workspace_id == workspace_id,
                AgentThread.created_by == actor_id,
            )
            .exists(),
        ),
    )
