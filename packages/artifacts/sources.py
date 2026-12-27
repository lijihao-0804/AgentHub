"""Eligibility of run evidence for workspace artifacts and handoff creation."""

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.artifacts.models import Artifact


def eligible_run():
    # Unknown external effects require human reconciliation. A handoff must
    # not change the run or imply that the action succeeded.
    return (AgentRun.status == "SUCCEEDED") | (
        (AgentRun.status == "NEEDS_ATTENTION") & (AgentRun.failure_code == "UNKNOWN_OUTCOME")
    )


def visible_source():
    return Artifact.run_id.is_(None) | (
        select(AgentRun.id)
        .where(
            AgentRun.workspace_id == Artifact.workspace_id,
            AgentRun.thread_id == Artifact.thread_id,
            AgentRun.id == Artifact.run_id,
            eligible_run(),
        )
        .exists()
    )
