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
    EvaluationExperimentVariant,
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

    async def require_run_creation(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        thread_id: UUID,
        executor_id: UUID | None,
        client_token: str,
        user_input: str,
        input_hash: str,
        agent_version_id: UUID,
        case_id: UUID | None,
        turn_index: int | None,
    ) -> bool:
        budgeted = await self._check_submission(
            session,
            workspace_id,
            thread_id,
            executor_id,
            client_token,
            user_input,
            agent_version_id=agent_version_id,
            case_id=case_id,
            turn_index=turn_index,
        )
        if budgeted and input_hash != hashlib.sha256(user_input.encode()).hexdigest():
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID", "The reserved turn input hash is invalid.", 409
            )
        return budgeted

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
        *,
        agent_version_id: UUID | None = None,
        case_id: UUID | None = None,
        turn_index: int | None = None,
    ) -> bool:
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
        if capped_episode is None and case_id is None:
            return False
        if (
            capped_episode is not None
            and executor_id is not None
            and case_id in (None, capped_episode)
        ):
            # The first reservation precedes bind_thread. Match the reserved
            # thread above, then the persisted executor, token and input.
            turn = InteractiveEpisodeTurn
            case = EvaluationExperimentCaseResult
            run = EvaluationExperimentRun
            variant = EvaluationExperimentVariant
            reservation_query = (
                select(turn.case_id)
                .join(case, case.id == turn.case_id)
                .join(run, run.id == case.experiment_run_id)
                .where(
                    turn.workspace_id == workspace_id,
                    turn.case_id == capped_episode,
                    turn.client_token == client_token,
                    turn.dispatch_status == "RESERVED",
                    turn.thread_turn_id.is_(None),
                    turn.agent_run_id.is_(None),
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
                .with_for_update(read=True, of=(run, case, turn))
            )
            if agent_version_id is not None:
                reservation_query = reservation_query.join(
                    variant, variant.id == case.experiment_variant_id
                ).where(
                    variant.workspace_id == workspace_id,
                    variant.agent_version_id == agent_version_id,
                )
            if turn_index is not None:
                reservation_query = reservation_query.where(turn.turn_index == turn_index)
            reservation = await session.scalar(reservation_query)
            if reservation is not None:
                return True
        raise AgentHubError(
            "INTERACTIVE_CASE_EXECUTOR_REQUIRED",
            "Only the evaluation executor can submit turns to this budgeted episode.",
            409,
        )
