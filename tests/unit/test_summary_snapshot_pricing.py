"""Offline checks for the summary price boundary and historical hash format."""

from contextlib import nullcontext
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.agent_runtime.summary_helpers import _pricing_snapshot_content_hash, _reservation_cost
from packages.agent_runtime.summary_service import SummaryJobService, SummaryServiceError
from packages.evaluation.models import PricingSnapshot
from packages.evaluation.pricing_adapter import SnapshotPricing
from packages.evaluation.reproducibility import pricing_snapshot_content_hash


def _row():
    row = PricingSnapshot(
        id=uuid4(),
        workspace_id=uuid4(),
        name="offline",
        provider="provider",
        model="summary",
        currency="USD",
        input_price_per_1m=Decimal("2.00000000"),
        cached_input_price_per_1m=Decimal("3.00000000"),
        output_price_per_1m=Decimal("4.00000000"),
        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
        source_note="reviewed",
    )
    row.content_hash = pricing_snapshot_content_hash(row)
    return row


def _criteria(row):
    return dict(
        workspace_id=row.workspace_id,
        provider=row.provider,
        model=row.model,
        effective_before=row.effective_at,
    )


@pytest.mark.asyncio
async def test_frozen_price_uses_exact_locked_id_and_original_hash():
    row = _row()
    session = AsyncMock()
    session.scalar.return_value = row
    reader = SnapshotPricing()
    service = SummaryJobService(lambda: nullcontext(session), snapshot_pricing=reader)
    selected = await service.resolve_applicable_pricing(**_criteria(row))
    assert selected == row.id
    dialect = postgresql.dialect()
    statement = session.scalar.await_args.args[0].compile(dialect=dialect)
    sql = " ".join(str(statement).split())
    for column in ("workspace_id", "provider", "model"):
        assert f"pricing_snapshots.{column} =" in sql
    assert "pricing_snapshots.effective_at <=" in sql
    assert (
        "ORDER BY pricing_snapshots.effective_at DESC, pricing_snapshots.created_at DESC, "
        "pricing_snapshots.id DESC LIMIT" in sql
    )
    assert set(_criteria(row).values()) <= set(statement.params.values())

    price = await reader.locked_snapshot(
        session, workspace_id=row.workspace_id, snapshot_id=selected
    )
    locked = session.scalar.await_args.args[0].compile(dialect=dialect)
    assert "pricing_snapshots.workspace_id =" in str(locked)
    assert "pricing_snapshots.id =" in str(locked)
    assert str(locked).endswith("FOR SHARE")
    assert set(locked.params.values()) == {row.workspace_id, selected}
    row.input_price_per_1m = Decimal("50")
    assert _pricing_snapshot_content_hash(price) == price.content_hash == row.content_hash
    assert _reservation_cost(price, input_tokens=100, output_tokens=50) == Decimal("0.0005")
    with pytest.raises(FrozenInstanceError):
        price.currency = "EUR"
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["unwired", "missing", "workspace", "model", "provider", "future", "tampered"]
)
async def test_applicable_price_fails_closed(case):
    row = _row()
    criteria = _criteria(row)
    if case == "workspace":
        criteria["workspace_id"] = uuid4()
    elif case in ("provider", "model"):
        criteria[case] = "other"
    elif case == "future":
        criteria["effective_before"] -= timedelta(seconds=1)
    elif case == "tampered":
        row.output_price_per_1m += Decimal("1")
    session = AsyncMock()
    session.scalar.return_value = None if case == "missing" else row
    service = SummaryJobService(
        lambda: nullcontext(session),
        snapshot_pricing=None if case == "unwired" else SnapshotPricing(),
    )
    with pytest.raises(SummaryServiceError) as error:
        await service.resolve_applicable_pricing(**criteria)
    assert error.value.code == "SUMMARY_PRICING_UNAVAILABLE"
    if case == "unwired":
        session.scalar.assert_not_awaited()
