"""Shared hard caps over the existing per-attempt Run budget ledger."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt, RunBudgetLedgerError
from packages.model_gateway.contracts import ModelResponse
from packages.model_gateway.pilot_budget_models import (
    SupportPilotBudget,
    SupportPilotReceipt,
    SupportPilotRun,
)
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetReservation

PilotStage = Literal["DEV", "HOLDOUT", "RESERVE"]
SUPPORT_PILOT_TOTAL = Decimal("30")
SUPPORT_PILOT_LIMITS: dict[str, Decimal] = {
    "DEV": Decimal("6"),
    "HOLDOUT": Decimal("18"),
    "RESERVE": Decimal("6"),
}


async def lock_support_pilot(
    session: AsyncSession, workspace_id: UUID
) -> SupportPilotBudget | None:
    return await session.scalar(
        select(SupportPilotBudget)
        .where(SupportPilotBudget.workspace_id == workspace_id)
        .with_for_update()
    )


async def bind_support_pilot_run(
    session: AsyncSession, *, workspace_id: UUID, run_id: UUID, stage: PilotStage
) -> None:
    await session.execute(
        insert(SupportPilotRun)
        .values(workspace_id=workspace_id, run_id=run_id, stage=stage)
        .on_conflict_do_nothing(index_elements=["workspace_id", "run_id"])
    )
    row = await session.get(SupportPilotRun, (workspace_id, run_id))
    if row is None or row.stage != stage:
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_STAGE_MISMATCH", "This Run belongs to another pilot stage."
        )


async def check_support_pilot_reservation(
    session: AsyncSession, *, workspace_id: UUID, run_id: UUID, amount: Decimal, currency: str
) -> None:
    """Serialize all consuming reservations and inspect their current durable state."""
    if await lock_support_pilot(session, workspace_id) is None:
        return
    binding = await session.get(SupportPilotRun, (workspace_id, run_id))
    if binding is None or currency != "CNY":
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_BINDING_REQUIRED", "This Run has no CNY pilot budget binding."
        )
    await check_support_pilot_available(session, workspace_id, binding.stage, amount)


async def check_support_pilot_available(
    session: AsyncSession, workspace_id: UUID, stage: str, amount: Decimal
) -> None:
    """Check affordability after the caller locks the pilot row."""
    attempt = RunBudgetAttempt
    receipt = SupportPilotReceipt
    occupied = case(
        (attempt.status == "SETTLED", attempt.settlement_amount), else_=attempt.reserved_amount
    )
    unconfirmed = or_(
        attempt.status == "UNKNOWN_OUTCOME",
        and_(
            attempt.status == "RESERVED",
            receipt.attempt_identity.is_(None),
            or_(
                AgentRun.execution_owner.is_(None),
                AgentRun.execution_lease_expires_at.is_(None),
                AgentRun.execution_lease_expires_at <= func.now(),
            ),
        ),
    )
    totals = await session.execute(
        select(
            SupportPilotRun.stage,
            func.sum(occupied),
            func.count().filter(unconfirmed),
        )
        .select_from(attempt)
        .join(
            SupportPilotRun,
            and_(
                SupportPilotRun.workspace_id == attempt.workspace_id,
                SupportPilotRun.run_id == attempt.run_id,
            ),
        )
        .join(
            AgentRun,
            and_(AgentRun.workspace_id == attempt.workspace_id, AgentRun.id == attempt.run_id),
        )
        .outerjoin(
            receipt,
            and_(
                receipt.workspace_id == attempt.workspace_id,
                receipt.run_id == attempt.run_id,
                receipt.attempt_identity == attempt.attempt_identity,
            ),
        )
        .where(attempt.workspace_id == workspace_id)
        .group_by(SupportPilotRun.stage)
    )
    balances = {}
    for stage_name, total, unknown_count in totals:
        if unknown_count:
            raise RunBudgetLedgerError(
                "SUPPORT_PILOT_RECONCILIATION_REQUIRED",
                "A prior pilot attempt has no confirmed outcome. Reconcile it before dispatch.",
            )
        balances[stage_name] = total
    if (
        balances.get(stage, Decimal(0)) + amount > SUPPORT_PILOT_LIMITS[stage]
        or sum(balances.values(), Decimal(0)) + amount > SUPPORT_PILOT_TOTAL
    ):
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_INSUFFICIENT_FUNDS",
            "The support pilot cannot reserve this request under its stage and total caps.",
        )


async def record_support_pilot_receipt(
    session: AsyncSession,
    reservation: ModelAttemptBudgetReservation,
    response: ModelResponse,
    *,
    max_input_tokens: int,
    max_output_tokens: int,
) -> bool:
    """Retain token evidence without releasing or settling the original hold."""
    scope = (reservation.workspace_id, reservation.run_id)
    if await session.get(SupportPilotRun, scope) is None:
        return False
    usage, provider_id = response.usage, response.provider_response_id
    if (
        usage is None
        or not isinstance(provider_id, str)
        or not 1 <= len(provider_id) <= 256
        or not provider_id.isascii()
        or not provider_id.isprintable()
        or usage.input_tokens > max_input_tokens
        or usage.output_tokens > max_output_tokens
    ):
        return True
    await session.execute(
        insert(SupportPilotReceipt)
        .values(
            workspace_id=reservation.workspace_id,
            run_id=reservation.run_id,
            attempt_identity=reservation.attempt_identity,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            provider_response_id=provider_id,
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "run_id", "attempt_identity"])
    )
    return False
