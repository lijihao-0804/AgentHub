"""Evaluation-owned checks for ordinary thread operations."""

import hashlib
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_models import CaseBudgetAccount
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisode,
    InteractiveEpisodeTurn,
)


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

    async def require_turn_opening(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        thread_id: UUID,
        executor_id: UUID | None,
        client_token: str,
        user_input: str,
    ) -> None:
        await self._check_submission(
            session, workspace_id, thread_id, executor_id, client_token, user_input
        )

    async def require_standard_submission(
        self, session: AsyncSession, *, workspace_id: UUID, thread_id: UUID
    ) -> None:
        await self._check_submission(session, workspace_id, thread_id)

    async def _check_submission(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        thread_id: UUID,
        executor_id: UUID | None = None,
        client_token: str = "",
        user_input: str = "",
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
        if capped_episode is None:
            return
        if executor_id is not None:
            # The first reservation precedes bind_thread. Match the reserved
            # thread above, then the persisted executor, token and input.
            turn = InteractiveEpisodeTurn
            case = EvaluationExperimentCaseResult
            run = EvaluationExperimentRun
            reservation = await session.scalar(
                select(turn.case_id)
                .join(case, case.id == turn.case_id)
                .join(run, run.id == case.experiment_run_id)
                .where(
                    turn.workspace_id == workspace_id,
                    turn.case_id == capped_episode,
                    turn.client_token == client_token,
                    turn.dispatch_status == "RESERVED",
                    turn.input_hash.in_(
                        [
                            canonical_json_hash(user_input),
                            hashlib.sha256(user_input.encode()).hexdigest(),
                        ]
                    ),
                    case.workspace_id == workspace_id,
                    case.status == "RUNNING",
                    run.workspace_id == workspace_id,
                    run.created_by == executor_id,
                    run.status == "RUNNING",
                )
                .with_for_update(read=True, of=turn)
            )
            if reservation is not None:
                return
        raise AgentHubError(
            "INTERACTIVE_CASE_EXECUTOR_REQUIRED",
            "Only the evaluation executor can submit turns to this budgeted episode.",
            409,
        )
