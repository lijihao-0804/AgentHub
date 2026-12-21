"""Shared types for drivers, result persistence and replay."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)


@dataclass(frozen=True)
class CaseExecutionObservation:
    observation: dict[str, Any]
    agent_run_id: UUID | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    cost_amount: Decimal | None = None
    cost_currency: str | None = None
    model_attempts: tuple[dict[str, Any], ...] = ()
    model_attempts_complete: bool = False
    aggregate_billing_complete: bool = True
    failure_code: str | None = None
    safe_failure_message: str | None = None
    # None preserves the conservative billing-based coverage of legacy drivers.
    aggregate_tokens_complete: bool | None = None


@dataclass(frozen=True)
class PreparedCaseExecution:
    agent_run_id: UUID | None
    execute: Callable[[], Awaitable[CaseExecutionObservation]]
    preparation_observation: dict[str, Any] | None = None


class CaseExecutionDriver(Protocol):
    async def execute(
        self,
        session: AsyncSession | None = None,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> CaseExecutionObservation: ...
