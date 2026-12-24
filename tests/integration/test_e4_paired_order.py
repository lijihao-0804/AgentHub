"""Native DEV rows only. No model execution or HOLDOUT exposure."""

import asyncio
from functools import partialmethod
from itertools import product
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentVariant as Arm,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1, order_slots
from packages.evaluation.reproducibility import case_execution_key
from packages.evaluation.runner import ExperimentRunner, _parse_run_execution_policy
from tests.integration import test_m7c_experiment_runner as fixture

db_factory = fixture.db_factory
migrated_database = fixture.migrated_database
pytestmark = [*fixture.pytestmark, pytest.mark.asyncio]


async def _plan(session, policy, size, repetitions=3):
    base = await fixture._seed(session, label=f"paired-{uuid4().hex}")
    with pytest.MonkeyPatch.context() as patch:
        # The existing fixture publishes the experiment and creates the run.
        patch.setattr(
            ExperimentService,
            "create_experiment",
            partialmethod(ExperimentService.create_experiment, budget_policy=policy),
        )
        return await fixture._ready_run(session, base, case_count=size, repetitions=repetitions)


@pytest.mark.parametrize("paired", [True, False])
async def test_native_claim_order_and_resume(db_factory, paired):
    size = 11
    policy = {"case_order": PAIRED_WAVES_V1} if paired else {}
    expected = order_slots(size) if paired else list(product(range(size), range(2), range(3)))
    runner = ExperimentRunner(db_factory)
    async with db_factory() as session:
        run = await _plan(session, policy, size)
        run_id = run.id
        assert run.budget_policy == policy
        item_rows = await session.execute(
            select(Item.ordinal, Item.id).where(Item.dataset_version_id == run.dataset_version_id)
        )
        arm_rows = await session.execute(
            select(Arm.ordinal, Arm.id).where(Arm.experiment_id == run.experiment_id)
        )
        items, arms = dict(item_rows.all()), dict(arm_rows.all())
        assert await runner.prepare_run(session, run_id=run_id) == len(expected)
        claim = dict(run_id=run_id, owner="paired")
        assert await runner.claim_run(session, **claim, lease_seconds=120)
        generation = await session.scalar(select(Run.lease_generation).where(Run.id == run_id))
        fence = dict(**claim, generation=generation)
        assert await runner.claim_case(session, **claim, generation=generation - 1) is None
        parsed = _parse_run_execution_policy(policy, settings=SimpleNamespace())
        if paired:
            stale = _parse_run_execution_policy({}, settings=SimpleNamespace())
            with pytest.raises(AgentHubError, match="order changed"):
                await runner.claim_case(session, **fence, _policy=stale)
        for index, (item, arm, wave) in enumerate(expected):
            if index == 9:
                # Re-delivery rebuilds the same keys, without rerunning the first nine slots.
                await runner.prepare_run(session, run_id=run_id)
            args = claim if index == 0 else fence
            if index >= 2:
                args = {**fence, "_policy": parsed}
            case = await runner.claim_case(session, **args)
            assert case is not None
            assert case.case_execution_key == case_execution_key(
                run_id, arms[arm], items[item], wave
            )
            assert await runner.fail_case(
                session, **fence, case_id=case.id, failure_code="TEST", safe_message="Test only"
            )
        assert await runner.claim_case(session, **fence) is None
        assert await runner._fail_run(session, **fence, failure_code="TEST", safe_message="Done")


async def test_locked_leader_is_skipped_then_available_again(db_factory):
    runner = ExperimentRunner(db_factory)
    async with db_factory() as session, db_factory() as blocker:
        run = await _plan(session, {"case_order": PAIRED_WAVES_V1}, 2)
        claim = dict(run_id=run.id, owner="paired")
        await runner.prepare_run(session, run_id=run.id)
        assert await runner.claim_run(session, **claim, lease_seconds=120)
        first = await blocker.scalar(
            select(Case.id)
            .join(Item, Item.id == Case.dataset_item_id)
            .join(Arm, Arm.id == Case.experiment_variant_id)
            .where(
                Case.experiment_run_id == run.id,
                Case.repetition_index == 0,
                Item.ordinal == 0,
                Arm.ordinal == 0,
            )
            .with_for_update(of=Case)
        )
        assert first is not None
        other = await asyncio.wait_for(runner.claim_case(session, **claim), timeout=5)
        assert other is not None and other.id != first
        await blocker.rollback()
        resumed = await runner.claim_case(session, **claim)
        assert resumed is not None and resumed.id == first
        assert await runner._fail_run(
            session,
            **claim,
            generation=resumed.lease_generation,
            failure_code="TEST",
            safe_message="Done",
        )


async def test_invalid_shape_fails_before_run_creation(db_factory):
    async with db_factory() as session:
        with pytest.raises(AgentHubError, match="repetitions"):
            await _plan(session, {"case_order": PAIRED_WAVES_V1}, 2, repetitions=2)
