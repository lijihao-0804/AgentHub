"""Formal HOLDOUT exposure budgets are enforced at ExperimentService.create_run."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    EvaluationHoldoutBudget,
)
from packages.evaluation.models import (
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
)
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import (
    _item,
    _manager_context,
    _pricing,
    _published_version,
)

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _prepare_experiment(
    session,
    base: dict[str, object],
    *,
    dataset_version_id: UUID,
    pricing_id: UUID,
    purpose: str,
    max_exposures: int | None,
) -> tuple[ExperimentService, object, UUID]:
    context = _manager_context(base)
    service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
    experiment = await service.create_experiment(
        session,
        context=context,
        name=f"holdout-{purpose}-{uuid4().hex}",
        description=None,
        dataset_version_id=dataset_version_id,
        split="DEV" if purpose == "DEVELOPMENT" else "HOLDOUT",
        purpose=purpose,
        budget_policy=(
            None if max_exposures is None else {"holdout_max_exposures": max_exposures}
        ),
    )
    experiment_id = experiment.id
    await service.add_variant(
        session,
        context=context,
        experiment_id=experiment_id,
        label="candidate",
        agent_version_id=base["version"].id,
        pricing_snapshot_id=pricing_id,
        ordinal=0,
    )
    await service.finalize_experiment(session, context=context, experiment_id=experiment_id)
    return service, context, experiment_id


async def test_holdout_validation_requires_budget_policy(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-required-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        with pytest.raises(AgentHubError) as raised:
            await ExperimentService(StaticBuildIdentityProvider("1" * 40)).create_experiment(
                session,
                context=_manager_context(base),
                name="missing quota",
                description=None,
                dataset_version_id=dataset_version.id,
                split="HOLDOUT",
                purpose="HOLDOUT_VALIDATION",
            )
    assert raised.value.code == "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED"
    assert raised.value.status_code == 422


async def test_holdout_budget_rejects_integer_overflow(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-overflow-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        with pytest.raises(AgentHubError) as raised:
            await ExperimentService(StaticBuildIdentityProvider("2" * 40)).create_experiment(
                session,
                context=_manager_context(base),
                name="oversized quota",
                description=None,
                dataset_version_id=dataset_version.id,
                split="HOLDOUT",
                purpose="HOLDOUT_VALIDATION",
                budget_policy={"holdout_max_exposures": 2_147_483_648},
            )
    assert raised.value.code == "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED"
    assert raised.value.status_code == 422


async def test_repeated_create_consumes_distinct_exposures_until_shared_limit(
    db_factory,
) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-repeat-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        pricing = await _pricing(session, base)
        service, context, experiment_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="HOLDOUT_VALIDATION",
            max_exposures=2,
        )

        _first, first_exposure = await service.create_run(
            session, context=context, experiment_id=experiment_id
        )
        _second, second_exposure = await service.create_run(
            session, context=context, experiment_id=experiment_id
        )
        assert (first_exposure, second_exposure) == (1, 2)

        with pytest.raises(AgentHubError) as exhausted:
            await service.create_run(session, context=context, experiment_id=experiment_id)
        assert exhausted.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
        await session.commit()

        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentRun.id)).where(
                    EvaluationExperimentRun.workspace_id == base["workspace_id"],
                    EvaluationExperimentRun.experiment_id == experiment_id,
                )
            )
            == 2
        )
        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentHoldoutExposure.id)).where(
                    EvaluationExperimentHoldoutExposure.workspace_id
                    == base["workspace_id"],
                    EvaluationExperimentHoldoutExposure.dataset_version_id
                    == dataset_version.id,
                )
            )
            == 2
        )
        budget = await session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
        assert budget is not None
        assert (budget.max_exposures, budget.used_exposures) == (2, 2)


async def test_shared_scope_serializes_concurrent_purposes(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-shared-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        pricing = await _pricing(session, base)
        _service, context, validation_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="HOLDOUT_VALIDATION",
            max_exposures=1,
        )
        _same_service, _same_context, release_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="RELEASE_GATE",
            max_exposures=1,
        )

    async def attempt(experiment_id: UUID):
        async with db_factory() as session:
            try:
                run, exposure_index = await ExperimentService(
                    StaticBuildIdentityProvider("e" * 40)
                ).create_run(session, context=context, experiment_id=experiment_id)
                return "SUCCEEDED", run.id, exposure_index
            except AgentHubError as error:
                # A caller can commit after handling a quota rejection. No uncharged
                # Run or exposure may become durable through that commit.
                await session.commit()
                return error.code, None, None

    results = await asyncio.gather(attempt(validation_id), attempt(release_id))
    assert sorted(result[0] for result in results) == [
        "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED",
        "SUCCEEDED",
    ]
    assert [result[2] for result in results if result[0] == "SUCCEEDED"] == [1]

    async with db_factory() as session:
        experiment_ids = (validation_id, release_id)
        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentRun.id)).where(
                    EvaluationExperimentRun.workspace_id == base["workspace_id"],
                    EvaluationExperimentRun.experiment_id.in_(experiment_ids),
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentHoldoutExposure.id)).where(
                    EvaluationExperimentHoldoutExposure.workspace_id
                    == base["workspace_id"],
                    EvaluationExperimentHoldoutExposure.dataset_version_id
                    == dataset_version.id,
                )
            )
            == 1
        )
        budget = await session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
        assert budget is not None
        assert budget.used_exposures == 1


async def test_looser_request_cannot_expand_frozen_shared_limit(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-expand-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        pricing = await _pricing(session, base)
        service, context, validation_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="HOLDOUT_VALIDATION",
            max_exposures=1,
        )
        await service.create_run(session, context=context, experiment_id=validation_id)

        _service, _context, release_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="RELEASE_GATE",
            max_exposures=2,
        )
        with pytest.raises(AgentHubError) as conflict:
            await ExperimentService(
                StaticBuildIdentityProvider("e" * 40)
            ).create_run(session, context=context, experiment_id=release_id)
        assert conflict.value.code == "EVALUATION_HOLDOUT_BUDGET_POLICY_CONFLICT"
        await session.commit()

        budget = await session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
        assert budget is not None
        assert budget.max_exposures == 1
        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentRun.id)).where(
                    EvaluationExperimentRun.workspace_id == base["workspace_id"],
                    EvaluationExperimentRun.experiment_id == release_id,
                )
            )
            == 0
        )


async def test_legacy_budget_and_exposure_rows_are_preserved(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-legacy-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session,
            base,
            items=[_item("holdout", split="HOLDOUT", ordinal=0)],
        )
        pricing = await _pricing(session, base)
        service, context, experiment_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="HOLDOUT_VALIDATION",
            max_exposures=2,
        )
        legacy_budget = EvaluationHoldoutBudget(
            workspace_id=base["workspace_id"],
            dataset_version_id=dataset_version.id,
            release_cycle="HOLDOUT_VALIDATION",
            max_exposures=5,
            used_exposures=1,
            created_by=base["user"].id,
        )
        session.add(legacy_budget)
        session.add(
            EvaluationExperimentHoldoutExposure(
                workspace_id=base["workspace_id"],
                dataset_version_id=dataset_version.id,
                experiment_id=experiment_id,
                experiment_run_id=None,
                exposure_index=1,
                purpose="HOLDOUT_VALIDATION",
                created_by=base["user"].id,
            )
        )
        await session.commit()

        _service, _context, permissive_experiment_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="RELEASE_GATE",
            max_exposures=6,
        )
        with pytest.raises(AgentHubError) as legacy_conflict:
            await ExperimentService(
                StaticBuildIdentityProvider("e" * 40)
            ).create_run(
                session,
                context=context,
                experiment_id=permissive_experiment_id,
            )
        assert legacy_conflict.value.code == "EVALUATION_HOLDOUT_BUDGET_POLICY_CONFLICT"
        await session.commit()
        assert (
            await session.scalar(
                select(EvaluationHoldoutBudget.id).where(
                    EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                    EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                    EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
                )
            )
            is None
        )

        run, exposure_index = await service.create_run(
            session, context=context, experiment_id=experiment_id
        )
        assert run is not None
        assert exposure_index == 2

        await session.refresh(legacy_budget)
        assert (legacy_budget.release_cycle, legacy_budget.max_exposures) == (
            "HOLDOUT_VALIDATION",
            5,
        )
        assert legacy_budget.used_exposures == 1
        shared_budget = await session.scalar(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
        assert shared_budget is not None
        assert (shared_budget.max_exposures, shared_budget.used_exposures) == (2, 2)


async def test_dev_run_creates_no_budget_or_exposure(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3-dev-{uuid4().hex}")
        _, dataset_version = await _published_version(session, base)
        pricing = await _pricing(session, base)
        service, context, experiment_id = await _prepare_experiment(
            session,
            base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            purpose="DEVELOPMENT",
            max_exposures=None,
        )
        _run, exposure_index = await service.create_run(
            session, context=context, experiment_id=experiment_id
        )
        assert exposure_index is None
        assert (
            await session.scalar(
                select(func.count(EvaluationExperimentHoldoutExposure.id)).where(
                    EvaluationExperimentHoldoutExposure.workspace_id
                    == base["workspace_id"],
                    EvaluationExperimentHoldoutExposure.dataset_version_id
                    == dataset_version.id,
                )
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count(EvaluationHoldoutBudget.id)).where(
                    EvaluationHoldoutBudget.workspace_id == base["workspace_id"],
                    EvaluationHoldoutBudget.dataset_version_id == dataset_version.id,
                )
            )
            == 0
        )
