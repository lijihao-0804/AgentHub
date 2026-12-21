"""Evaluation-owned checks for ordinary thread operations."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_models import CaseBudgetAccount
from packages.evaluation.models import InteractiveEpisode


class ThreadProtection:
    async def require_deletable(
        self, session: AsyncSession, *, workspace_id: UUID, thread_id: UUID
    ) -> None:
        episode = await session.scalar(
            select(InteractiveEpisode.case_id).where(
                InteractiveEpisode.workspace_id == workspace_id,
                InteractiveEpisode.reserved_thread_id == thread_id,
            )
        )
        if episode is not None:
            raise AgentHubError(
                "EVALUATION_EVIDENCE_RETAINED",
                "The thread contains retained interactive evaluation evidence.",
                409,
            )

    async def require_standard_submission(
        self, session: AsyncSession, *, workspace_id: UUID, thread_id: UUID
    ) -> None:
        capped_episode = await session.scalar(
            select(InteractiveEpisode.case_id)
            .join(
                CaseBudgetAccount,
                (CaseBudgetAccount.workspace_id == InteractiveEpisode.workspace_id)
                & (CaseBudgetAccount.case_id == InteractiveEpisode.case_id),
            )
            .where(
                InteractiveEpisode.workspace_id == workspace_id,
                InteractiveEpisode.reserved_thread_id == thread_id,
            )
        )
        if capped_episode is not None:
            raise AgentHubError(
                "INTERACTIVE_CASE_EXECUTOR_REQUIRED",
                "Only the evaluation executor can submit turns to this budgeted episode.",
                409,
            )
