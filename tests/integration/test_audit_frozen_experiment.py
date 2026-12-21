"""READY data must match the finalized spec before spending one exposure or executing."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.runner import ExperimentRunner
from tests.integration.test_eval_holdout_enforced_p3 import (
    TEST_DATABASE_URL,
    _item,
    _prepare_experiment,
    _pricing,
    _published_version,
    _seed,
)
from tests.integration.test_eval_holdout_enforced_p3 import db_factory as db_factory
from tests.integration.test_eval_holdout_enforced_p3 import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="requires a disposable PostgreSQL instance"),
]


async def setup(session):
    base = await _seed(session, label=f"audit-{uuid4().hex}")
    _, dataset = await _published_version(
        session, base, items=[_item("holdout", split="HOLDOUT", ordinal=0)]
    )
    price = await _pricing(session, base)
    return await _prepare_experiment(
        session,
        base,
        dataset_version_id=dataset.id,
        pricing_id=price.id,
        purpose="HOLDOUT_VALIDATION",
        max_exposures=1,
    )


async def change_binding(session, experiment_id, drift):
    experiment = await session.get(EvaluationExperiment, experiment_id)
    if drift == "label":
        variant = await session.scalar(
            select(EvaluationExperimentVariant).where(
                EvaluationExperimentVariant.experiment_id == experiment_id
            )
        )
        variant.label = "after-freeze"
    elif drift == "budget":
        experiment.budget_policy = {"holdout_max_exposures": 2}
    elif drift == "manifest":
        experiment.evaluator_manifest = {**experiment.evaluator_manifest, "drift": True}
    elif drift == "purpose":
        experiment.purpose = "RELEASE_GATE"
    await session.commit()


@pytest.mark.parametrize("drift", ["label", "budget", "manifest", "purpose"])
async def test_no_exposure_for_changed_binding(db_factory, drift):
    async with db_factory() as session:
        service, context, experiment_id = await setup(session)
        await change_binding(session, experiment_id, drift)
        with pytest.raises(AgentHubError) as err:
            await service.create_run(session, context=context, experiment_id=experiment_id)
        assert err.value.status_code == 409
        for table in (EvaluationExperimentHoldoutExposure, EvaluationExperimentRun):
            assert not await session.scalar(
                select(func.count()).select_from(table).where(table.experiment_id == experiment_id)
            )


@pytest.mark.parametrize("drift", ["label", "purpose", "run_budget", "run_policy"])
async def test_worker_rechecks_stored_experiment_after_queueing(db_factory, drift):
    async with db_factory() as session:
        service, context, experiment_id = await setup(session)
        run, _ = await service.create_run(session, context=context, experiment_id=experiment_id)
        runner = ExperimentRunner(
            db_factory, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
        )
        await runner._validate_execution_plan(session, run_id=run.id)
        if drift == "purpose":
            # Matching mutable columns do not establish that either copy is still frozen.
            run.purpose = "RELEASE_GATE"
        elif drift == "run_budget":
            run.budget_policy = {}
        elif drift == "run_policy":
            assert run.execution_policy_version_id is not None
            run.execution_policy_version_id = None
        await change_binding(session, experiment_id, drift)
        with pytest.raises(AgentHubError) as exc:
            await runner._validate_execution_plan(session, run_id=run.id)
        assert exc.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
