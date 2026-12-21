"""Scoped price reads using the summary caller's existing transaction."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.summary_pricing import SummaryPrice
from packages.evaluation.models import PricingSnapshot


def _price(row: PricingSnapshot | None) -> SummaryPrice | None:
    if row is None:
        return None
    return SummaryPrice(
        id=row.id,
        workspace_id=row.workspace_id,
        name=row.name,
        provider=row.provider,
        model=row.model,
        currency=row.currency,
        input_price_per_1m=row.input_price_per_1m,
        output_price_per_1m=row.output_price_per_1m,
        cached_input_price_per_1m=row.cached_input_price_per_1m,
        effective_at=row.effective_at,
        source_note=row.source_note,
        content_hash=row.content_hash,
    )


class SnapshotPricing:
    async def applicable(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        provider: str,
        model: str,
        effective_before: datetime,
    ) -> SummaryPrice | None:
        return _price(
            await session.scalar(
                select(PricingSnapshot)
                .where(
                    PricingSnapshot.workspace_id == workspace_id,
                    PricingSnapshot.provider == provider,
                    PricingSnapshot.model == model,
                    PricingSnapshot.effective_at <= effective_before,
                )
                .order_by(
                    PricingSnapshot.effective_at.desc(),
                    PricingSnapshot.created_at.desc(),
                    PricingSnapshot.id.desc(),
                )
                .limit(1)
            )
        )

    async def locked_snapshot(
        self, session: AsyncSession, *, workspace_id: UUID, snapshot_id: UUID
    ) -> SummaryPrice | None:
        return _price(
            await session.scalar(
                select(PricingSnapshot)
                .where(
                    PricingSnapshot.workspace_id == workspace_id, PricingSnapshot.id == snapshot_id
                )
                .with_for_update(read=True)
            )
        )
