"""Read-only prices for summary admission and frozen dispatch reservations."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class SummaryPrice:
    id: UUID
    workspace_id: UUID
    name: str
    provider: str
    model: str
    currency: str
    input_price_per_1m: Decimal
    output_price_per_1m: Decimal
    cached_input_price_per_1m: Decimal | None
    effective_at: datetime
    source_note: str
    content_hash: str


class SnapshotPricingReader(Protocol):
    async def applicable(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        provider: str,
        model: str,
        effective_before: datetime,
    ) -> SummaryPrice | None: ...

    async def locked_snapshot(
        self, session: AsyncSession, *, workspace_id: UUID, snapshot_id: UUID
    ) -> SummaryPrice | None:
        """Read the exact price under a shared lock in the caller's transaction."""
        ...
