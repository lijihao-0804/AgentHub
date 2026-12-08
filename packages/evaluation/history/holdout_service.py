"""HOLDOUT budget service (V2-5c): atomic exposure consumption."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.holdout import EvaluationHoldoutBudget


class HoldoutBudgetService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_budget(
        self,
        *,
        workspace_id: UUID,
        dataset_version_id: UUID,
        release_cycle: str,
        max_exposures: int,
        created_by: UUID,
    ) -> EvaluationHoldoutBudget:
        budget = EvaluationHoldoutBudget(
            workspace_id=workspace_id,
            dataset_version_id=dataset_version_id,
            release_cycle=release_cycle,
            max_exposures=max_exposures,
            used_exposures=0,
            created_by=created_by,
        )
        self._session.add(budget)
        await self._session.flush()
        return budget

    async def consume(
        self,
        *,
        workspace_id: UUID,
        dataset_version_id: UUID,
        release_cycle: str,
        amount: int = 1,
    ) -> EvaluationHoldoutBudget:
        if amount <= 0:
            raise AgentHubError(
                "EVALUATION_HOLDOUT_AMOUNT_INVALID",
                "Holdout exposure amount must be a positive integer.",
                422,
            )
        result = await self._session.execute(
            update(EvaluationHoldoutBudget)
            .where(
                EvaluationHoldoutBudget.workspace_id == workspace_id,
                EvaluationHoldoutBudget.dataset_version_id == dataset_version_id,
                EvaluationHoldoutBudget.release_cycle == release_cycle,
                EvaluationHoldoutBudget.used_exposures + amount
                <= EvaluationHoldoutBudget.max_exposures,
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
        budget = await self._session.scalar(statement)
        assert budget is not None
        return budget
