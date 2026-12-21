"""Shared hard caps over the existing per-attempt Run budget ledger."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, any_, case, func, or_, select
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


@dataclass(frozen=True)
class SupportPilotBalance:
    billed: Decimal
    estimated: Decimal
    held: Decimal
    unconfirmed_attempts: int
    blocking_attempts: int = 0

    @property
    def occupied(self) -> Decimal:
        return self.billed + self.estimated + self.held


async def lock_support_pilot(
    session: AsyncSession, workspace_id: UUID
) -> SupportPilotBudget | None:
    return await session.scalar(
        select(SupportPilotBudget)
        .where(SupportPilotBudget.workspace_id == workspace_id)
        .execution_options(populate_existing=True)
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
    session: AsyncSession,
    *,
    workspace_id: UUID,
    run_id: UUID,
    amount: Decimal,
    currency: str,
    attestation_id: str | None = None,
) -> None:
    """Serialize all consuming reservations and inspect their current durable state."""
    pilot = await lock_support_pilot(session, workspace_id)
    if pilot is None and attestation_id is None:
        return
    if pilot is None or (attestation_id is not None and pilot.attestation_id != attestation_id):
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_PRICE_MISMATCH", "The active pilot billing proof changed."
        )
    binding = await session.get(SupportPilotRun, (workspace_id, run_id))
    if binding is None or currency != "CNY":
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_BINDING_REQUIRED", "This Run has no CNY pilot budget binding."
        )
    await check_support_pilot_available(
        session, workspace_id, binding.stage, amount, metered=pilot.metered_basis is not None
    )


async def check_support_pilot_available(
    session: AsyncSession, workspace_id: UUID, stage: str, amount: Decimal, *, metered: bool
) -> None:
    """Check affordability after the caller locks the pilot row."""
    balances = await read_support_pilot_balances(session, workspace_id)
    if any(
        balance.blocking_attempts if metered else balance.unconfirmed_attempts
        for balance in balances.values()
    ):
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_RECONCILIATION_REQUIRED",
            "A prior pilot attempt needs reconciliation before further dispatch.",
        )
    stage_total = balances[stage].occupied if stage in balances else Decimal(0)
    if (
        stage_total + amount > SUPPORT_PILOT_LIMITS[stage]
        or sum(balance.occupied for balance in balances.values()) + amount > SUPPORT_PILOT_TOTAL
    ):
        raise RunBudgetLedgerError(
            "SUPPORT_PILOT_INSUFFICIENT_FUNDS",
            "The support pilot cannot reserve this request under its stage and total caps.",
        )


async def read_support_pilot_balances(
    session: AsyncSession, workspace_id: UUID
) -> dict[str, SupportPilotBalance]:
    attempt = RunBudgetAttempt
    receipt = SupportPilotReceipt
    pilot = SupportPilotBudget
    metered = (
        func.ceil(
            receipt.input_tokens * pilot.metered_input_rate * 100
            + receipt.output_tokens * pilot.metered_output_rate * 100
        )
        / 100_000_000
    )
    metered_reservation = and_(
        attempt.status == "RESERVED",
        receipt.attempt_identity.is_not(None),
        pilot.metered_basis.is_not(None),
        or_(
            attempt.case_id.is_(None),
            attempt.basis_identity == pilot.metered_basis,
            attempt.basis_identity == any_(pilot.prior_metered_bases),
        ),
    )
    billed = attempt.status == "SETTLED"
    estimated = and_(metered_reservation, metered <= attempt.reserved_amount)
    blocking = or_(
        attempt.status == "UNKNOWN_OUTCOME",
        and_(metered_reservation, metered > attempt.reserved_amount),
    )
    unconfirmed = or_(
        blocking,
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
            func.sum(case((billed, attempt.settlement_amount), else_=0)),
            func.sum(case((estimated, metered), else_=0)),
            func.sum(case((or_(billed, estimated), 0), else_=attempt.reserved_amount)),
            func.count().filter(unconfirmed),
            func.count().filter(blocking),
        )
        .select_from(attempt)
        .join(pilot, pilot.workspace_id == attempt.workspace_id)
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
    return {
        stage: SupportPilotBalance(
            billed_amount, estimate_amount, held_amount, unknown_count, blocking_count
        )
        for (
            stage,
            billed_amount,
            estimate_amount,
            held_amount,
            unknown_count,
            blocking_count,
        ) in totals
    }


async def record_support_pilot_receipt(
    session: AsyncSession,
    reservation: ModelAttemptBudgetReservation,
    response: ModelResponse,
    *,
    max_input_tokens: int,
    max_output_tokens: int,
) -> bool:
    """Retain provider token evidence and report whether the run must stop."""
    scope = (reservation.workspace_id, reservation.run_id)
    if await session.get(SupportPilotRun, scope) is None:
        return False
    usage, provider_id = response.usage, response.provider_response_id
    if usage is not None and (
        usage.input_tokens > max_input_tokens or usage.output_tokens > max_output_tokens
    ):
        return True
    if (
        usage is None
        or not isinstance(provider_id, str)
        or not 1 <= len(provider_id) <= 256
        or not provider_id.isascii()
        or not provider_id.isprintable()
        or usage.total_tokens != usage.input_tokens + usage.output_tokens
    ):
        # A received model reply can still be usable when its cost is unknown.
        # Keep the full reservation so subsequent dispatches account for it.
        pilot = await session.get(SupportPilotBudget, reservation.workspace_id)
        return pilot is None or pilot.metered_basis is None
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


__all__ = [
    "PilotStage",
    "SUPPORT_PILOT_LIMITS",
    "SUPPORT_PILOT_TOTAL",
    "SupportPilotBalance",
    "bind_support_pilot_run",
    "check_support_pilot_available",
    "check_support_pilot_reservation",
    "lock_support_pilot",
    "read_support_pilot_balances",
    "record_support_pilot_receipt",
]
