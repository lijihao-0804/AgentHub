"""F11 retained interactive accounting at cancellation."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.evaluation import runner
from packages.evaluation.interactive_observation import observation_envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["live", "parent", "case", "flush", "owner", "generation"])
async def test_finish_lease_fence_after_waits(monkeypatch, window):
    now = datetime.now(UTC)
    monkeypatch.setattr(runner, "_now", lambda: now)
    run = SimpleNamespace(
        id=uuid4(),
        status="CANCEL_REQUESTED",
        lease_owner="live",
        lease_generation=2,
        lease_expires_at=now + timedelta(seconds=1),
    )
    session = AsyncMock()

    async def locked_parent(statement):
        nonlocal now
        if "FOR UPDATE" not in str(statement):
            return None
        if window == "parent":
            now += timedelta(seconds=2)
        if window == "owner":
            run.lease_owner = "other"
        if window == "generation":
            run.lease_generation += 1
        return run

    async def locked_cases(statement):
        nonlocal now
        if window == "case" and statement.is_select:
            now += timedelta(seconds=2)
        result = Mock()
        result.scalars.return_value = []
        return result

    async def flush():
        nonlocal now
        if window == "flush":
            now += timedelta(seconds=2)

    session.scalar.side_effect = locked_parent
    session.execute.side_effect = locked_cases
    session.flush.side_effect = flush
    success = await runner.ExperimentRunner(AsyncMock())._finish_run(
        session, run_id=run.id, owner="live", generation=2
    )
    if window == "live":
        assert success and run.lease_owner is None
        session.commit.assert_awaited_once()
        session.rollback.assert_not_awaited()
    else:
        assert not success and run.lease_owner is not None
        session.rollback.assert_awaited_once()
        session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cached, attempts, complete, expected",
    [
        (0, 1, True, Decimal("0.01000000")),
        (None, 1, False, None),
        (0, 2, True, None),
        (0, 1, False, None),
    ],
)
async def test_cancel_retained_usage(monkeypatch, cached, attempts, complete, expected):
    envelope = observation_envelope(
        runner.CaseExecutionObservation(
            observation={"executed_turn_count": 1},
            input_tokens=8,
            output_tokens=4,
            total_tokens=12,
            cached_tokens=cached,
            cost_amount=Decimal("99"),
            cost_currency="USD",
            aggregate_tokens_complete=True,
            aggregate_billing_complete=complete,
        )
    )
    recovered = {"envelope": envelope, "cleanup_status": "TEARDOWN_COMPLETE"}
    monkeypatch.setattr(
        runner.InteractiveLifecycle, "recover_case", AsyncMock(return_value=recovered)
    )
    variant = SimpleNamespace(
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        variant_metadata={},
        pricing_snapshot_id=uuid4(),
        pricing_snapshot_hash="a" * 64,
    )
    session = AsyncMock()
    session.scalar.side_effect = [uuid4(), variant, SimpleNamespace(resolved_spec={})]
    plan = SimpleNamespace(chain=[1], retry_policy=SimpleNamespace(max_attempts=attempts))
    monkeypatch.setattr(
        runner, "parse_frozen_agent_spec", lambda *a, **k: SimpleNamespace(model_plan=plan)
    )
    monkeypatch.setattr(runner, "pricing_snapshot_ids_from_metadata", lambda *a, **k: ())
    snapshot = SimpleNamespace(
        input_price_per_1m=500,
        output_price_per_1m=1500,
        cached_input_price_per_1m=None,
        currency="CNY",
    )
    monkeypatch.setattr(runner, "load_pricing_snapshots", AsyncMock(return_value=[snapshot]))
    monkeypatch.setattr(runner, "validate_frozen_pricing_chain", lambda *a, **k: None)
    case = SimpleNamespace(id=uuid4(), total_tokens=None, cost_amount=None)
    await runner._cancel_interactive_case(None, session, case)
    assert case.status == "CANCELLED"
    assert case.total_tokens == 12
    assert (case.input_tokens, case.output_tokens, case.cached_tokens) == (8, 4, cached)
    assert case.cost_amount == expected
    assert case.cost_currency == ("CNY" if expected is not None else None)
    assert (case.observation["cost_status"] == "KNOWN") == (expected is not None)
    assert case.observation["execution_complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_count, count", [(0, 0), (1, None), (2, 6)])
async def test_cancel_without_known_total(monkeypatch, turn_count, count):
    envelope = observation_envelope(
        runner.CaseExecutionObservation(
            observation={"executed_turn_count": turn_count},
            input_tokens=count,
            output_tokens=count,
            total_tokens=None if count is None else count * 2,
            cached_tokens=None if count is None else 0,
            aggregate_billing_complete=False,
            aggregate_tokens_complete=False if turn_count else None,
        )
    )
    recovered = {"envelope": envelope, "cleanup_status": "CLEANUP_BLOCKED"}
    monkeypatch.setattr(
        runner.InteractiveLifecycle, "recover_case", AsyncMock(return_value=recovered)
    )
    session = AsyncMock()
    session.scalar.return_value = None
    case = SimpleNamespace(id=uuid4())
    await runner._cancel_interactive_case(None, session, case)
    assert case.status == "CANCELLED"
    assert case.total_tokens is case.input_tokens is case.output_tokens is None
    assert case.cached_tokens is case.cost_amount is case.cost_currency is None
    assert case.observation["aggregate_tokens_complete"] is False
    assert case.observation["environment_lifecycle_status"] == "CLEANUP_BLOCKED"
