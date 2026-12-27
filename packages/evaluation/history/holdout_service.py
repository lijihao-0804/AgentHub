"""HOLDOUT budget service (V2-5c): atomic exposure consumption."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    MAX_HOLDOUT_EXPOSURES,
    EvaluationHoldoutBudget,
)


class HoldoutBudgetService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_shared_budget(
        self, *, workspace_id: UUID, dataset_version_id: UUID
    ) -> EvaluationHoldoutBudget | None:
        return await self._session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == workspace_id,
                EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )

    async def create_budget(
        self,
        *,
        workspace_id: UUID,
        dataset_version_id: UUID,
        release_cycle: str,
        max_exposures: int,
        created_by: UUID,
        used_exposures: int = 0,
    ) -> EvaluationHoldoutBudget:
        if (
            not isinstance(max_exposures, int)
            or isinstance(max_exposures, bool)
            or max_exposures <= 0
            or max_exposures > MAX_HOLDOUT_EXPOSURES
        ):
            raise AgentHubError(
                "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED",
                "The holdout exposure budget requires a positive integer limit.",
                422,
            )
        if (
            not isinstance(used_exposures, int)
            or isinstance(used_exposures, bool)
            or used_exposures < 0
            or used_exposures > MAX_HOLDOUT_EXPOSURES
        ):
            raise AgentHubError(
                "EVALUATION_HOLDOUT_AMOUNT_INVALID",
                "Existing holdout exposure usage must be a non-negative integer.",
                422,
            )
        await self._session.execute(
            insert(EvaluationHoldoutBudget)
            .values(
                workspace_id=workspace_id,
                dataset_version_id=dataset_version_id,
                release_cycle=release_cycle,
                max_exposures=max_exposures,
                used_exposures=used_exposures,
                created_by=created_by,
            )
            .on_conflict_do_nothing(
                index_elements=["workspace_id", "dataset_version_id", "release_cycle"]
            )
        )
        budget = await self._session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == workspace_id,
                EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                EvaluationHoldoutBudget.release_cycle == release_cycle,
            )
        )
        if budget is None:
            raise AgentHubError(
                "EVALUATION_HOLDOUT_BUDGET_NOT_CONFIGURED",
                "The holdout exposure budget could not be resolved.",
                409,
            )
        if max_exposures > budget.max_exposures:
            raise AgentHubError(
                "EVALUATION_HOLDOUT_BUDGET_POLICY_CONFLICT",
                "The request would expand the frozen shared holdout exposure limit.",
                409,
            )
        return budget

    async def reserve(
        self,
        *,
        workspace_id: UUID,
        dataset_version_id: UUID,
        release_cycle: str,
        max_exposures: int,
        existing_used_exposures: int,
        created_by: UUID,
    ) -> EvaluationHoldoutBudget:
        """Atomically create the shared budget and consume one exposure."""

        budget = await self.create_budget(
            workspace_id=workspace_id,
            dataset_version_id=dataset_version_id,
            release_cycle=release_cycle,
            max_exposures=max_exposures,
            used_exposures=existing_used_exposures,
            created_by=created_by,
        )
        if budget.used_exposures < existing_used_exposures:
            await self._session.execute(
                update(EvaluationHoldoutBudget)
                .where(
                    EvaluationHoldoutBudget.workspace_id == workspace_id,
                    EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                    EvaluationHoldoutBudget.release_cycle == release_cycle,
                )
                .values(
                    used_exposures=case(
                        (
                            EvaluationHoldoutBudget.used_exposures < existing_used_exposures,
                            existing_used_exposures,
                        ),
                        else_=EvaluationHoldoutBudget.used_exposures,
                    )
                )
            )
        return await self.consume(
            workspace_id=workspace_id,
            dataset_version_id=dataset_version_id,
            release_cycle=release_cycle,
            requested_limit=max_exposures,
        )

    async def consume(
        self,
        *,
        workspace_id: UUID,
        dataset_version_id: UUID,
        release_cycle: str,
        amount: int = 1,
        requested_limit: int | None = None,
    ) -> EvaluationHoldoutBudget:
        if (
            not isinstance(amount, int)
            or isinstance(amount, bool)
            or amount <= 0
            or amount > MAX_HOLDOUT_EXPOSURES
        ):
            raise AgentHubError(
                "EVALUATION_HOLDOUT_AMOUNT_INVALID",
                "Holdout exposure amount must be a positive PostgreSQL integer.",
                422,
            )
        # Apply the narrower experiment policy in the same conditional write.
        # It must not lower the shared ceiling for other experiments.
        if requested_limit is not None and (
            type(requested_limit) is not int or not 0 < requested_limit <= MAX_HOLDOUT_EXPOSURES
        ):
            raise AgentHubError(
                "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED", "Invalid exposure limit.", 422
            )
        result = await self._session.execute(
            update(EvaluationHoldoutBudget)
            .where(
                EvaluationHoldoutBudget.workspace_id == workspace_id,
                EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                EvaluationHoldoutBudget.release_cycle == release_cycle,
                EvaluationHoldoutBudget.used_exposures
                <= EvaluationHoldoutBudget.max_exposures - amount,
                EvaluationHoldoutBudget.used_exposures
                <= (requested_limit or MAX_HOLDOUT_EXPOSURES) - amount,
            )
            .values(used_exposures=EvaluationHoldoutBudget.used_exposures + amount)
        )
        if result.rowcount != 1:
            exists = await self._session.scalar(
                select(EvaluationHoldoutBudget.id).where(
                    EvaluationHoldoutBudget.workspace_id == workspace_id,
                    EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                    EvaluationHoldoutBudget.release_cycle == release_cycle,
                )
            )
            code = (
                "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
                if exists is not None
                else "EVALUATION_HOLDOUT_BUDGET_NOT_CONFIGURED"
            )
            raise AgentHubError(code, "The holdout exposure budget cannot be consumed.", 409)
        statement = select(EvaluationHoldoutBudget).where(
            EvaluationHoldoutBudget.workspace_id == workspace_id,
            EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
            EvaluationHoldoutBudget.release_cycle == release_cycle,
        )
        budget = await self._session.scalar(statement.execution_options(populate_existing=True))
        assert budget is not None
        return budget
