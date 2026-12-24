import sqlite3
from contextlib import closing
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.paired_order import PAIRED_WAVES_V1, order_slots, verify_case_order
from packages.evaluation.runner import ExperimentRunner, _claim_order, _parse_run_execution_policy


@pytest.mark.parametrize("size", [1, 7, 8, 9, 16, 19, 72])
def test_plan_is_a_complete_permutation_with_two_visits_per_block(size):
    plan = order_slots(size)
    assert sorted(plan) == list(product(range(size), range(2), range(3)))
    for wave in range(3):
        for first in range(0, size, 8):
            offset = 2 * (wave * size + first)
            items = list(range(first, min(first + 8, size)))
            leads = [(i, (i + wave) % 2, wave) for i in items]
            follows = [(i, 1 - arm, wave) for i, arm, _ in leads]
            assert plan[offset : offset + len(items) * 2] == leads + follows


def test_claim_sort_expressions_match_offline_plan():
    # Use just the three integer columns in memory, in reverse insertion order.
    columns = _claim_order(None)
    with closing(sqlite3.connect(":memory:")) as db:
        for col, size in zip(columns, (19, 2, 3), strict=True):
            table = col.class_.__tablename__
            db.execute(f"CREATE TABLE {table} ({col.key} INTEGER)")
            db.executemany(f"INSERT INTO {table} VALUES (?)", [(i,) for i in reversed(range(size))])
        for mode in (None, PAIRED_WAVES_V1):
            statement = select(*columns).order_by(*_claim_order(mode))
            sql = statement.compile(
                dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}
            )
            expected = order_slots(19) if mode else list(product(range(19), range(2), range(3)))
            assert db.execute(str(sql)).fetchall() == expected


@pytest.mark.parametrize("size", [0, -1, True, 2.0, "8"])
def test_size_must_be_a_positive_integer(size):
    with pytest.raises(ValueError):
        order_slots(size)


def test_order_requires_an_explicit_frozen_key():
    settings = SimpleNamespace(evaluation_runner_case_order=PAIRED_WAVES_V1)
    assert _parse_run_execution_policy({}, settings=settings).case_order is None
    policy = _parse_run_execution_policy(
        {"case_order": PAIRED_WAVES_V1, "max_concurrency": 4}, settings=settings
    )
    assert policy.case_order == PAIRED_WAVES_V1 and policy.max_concurrency == 4
    for value in (None, False, 1, [], {}, "", "default", "paired-waves-v2"):
        with pytest.raises(ValueError, match="case_order"):
            _parse_run_execution_policy({"case_order": value}, settings=settings)


@pytest.mark.asyncio
async def test_dispatch_claim_rechecks_order_under_the_same_lock():
    runner = ExperimentRunner(AsyncMock())
    session = AsyncMock()
    row = SimpleNamespace(status="PENDING")
    budget = {"case_order": PAIRED_WAVES_V1}
    session.execute.return_value = SimpleNamespace(one_or_none=lambda: (row, budget))
    fence = dict(run_id=uuid4(), owner="test", generation=7)
    legacy = _parse_run_execution_policy({}, settings=SimpleNamespace())
    with pytest.raises(AgentHubError, match="order changed"):
        await runner.claim_case(session, **fence, _policy=legacy)
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()
    assert row.status == "PENDING"

    session.reset_mock()
    policy = _parse_run_execution_policy(budget, settings=SimpleNamespace())
    assert await runner.claim_case(session, **fence, _policy=policy) is row
    session.execute.assert_awaited_once()
    session.commit.assert_awaited_once()
    sql = str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE OF evaluation_experiment_case_results SKIP LOCKED" in sql
    assert (row.status, row.lease_owner, row.lease_generation) == ("RUNNING", "test", 7)


@pytest.mark.asyncio
async def test_shape_checks_only_the_opted_in_split():
    session = AsyncMock()
    experiment = SimpleNamespace(
        id=1, workspace_id=2, dataset_version_id=3, split="DEV", repetitions=3, budget_policy={}
    )
    await verify_case_order(session, experiment)
    session.scalars.assert_not_awaited()

    experiment.budget_policy = {"case_order": PAIRED_WAVES_V1}
    variants = [SimpleNamespace(ordinal=i) for i in (1, 0)]
    session.scalars.return_value = [0, 1, 2]
    await verify_case_order(session, experiment, variants)
    for ordinals in ([], [1], [0, 2], [0, 0]):
        session.scalars.return_value = ordinals
        with pytest.raises(AgentHubError, match="contiguous"):
            await verify_case_order(session, experiment, variants)
    for arms in ([0], [1, 2], [0, 1, 2]):
        session.scalars.return_value = arms
        with pytest.raises(AgentHubError, match="variants"):
            await verify_case_order(session, experiment)
    experiment.repetitions = 2
    with pytest.raises(AgentHubError, match="repetitions"):
        await verify_case_order(session, experiment, variants)
