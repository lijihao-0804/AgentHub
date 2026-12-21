"""A retained DRAFT must not outlive a competing PostgreSQL finalization."""

import asyncio

import pytest
from sqlalchemy import select, text

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentVariant
from tests.integration.test_k2_snapshot_transaction import _wait_for_blocked_session
from tests.integration.test_m7b_experiments import (
    TEST_DATABASE_URL,
    _latest_agent,
    _manager_context,
    _pricing,
    _published_version,
)
from tests.integration.test_m7b_experiments import db_factory as db_factory
from tests.integration.test_m7b_experiments import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Requires disposable PostgreSQL"),
]


@pytest.mark.parametrize("operation", ["add", "finalize", "dirty_add"])
async def test_cached_draft_rechecks_status_after_lock_wait(db_factory, operation):
    service = ExperimentService(StaticBuildIdentityProvider("d" * 40))
    async with db_factory() as late, db_factory() as winner:
        base, _, version = await _latest_agent(late)
        context = _manager_context(base)
        _, dataset = await _published_version(late, base)
        pricing = await _pricing(late, base)
        cached = await service.create_experiment(
            late,
            context=context,
            name="K2 cached draft",
            description="original",
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
        )
        experiment_id = cached.id
        scope = dict(context=context, experiment_id=experiment_id)
        binding = dict(**scope, agent_version_id=version.id, pricing_snapshot_id=pricing.id)
        await service.add_variant(late, **binding, label="original", ordinal=0)
        assert cached.status == "DRAFT"
        pid = await late.scalar(text("SELECT pg_backend_pid()"))
        assert pid != await winner.scalar(text("SELECT pg_backend_pid()"))
        await service.get_experiment(winner, **scope, for_update=True)
        if operation == "dirty_add":
            cached.description = "unflushed"

        async def compete():
            with pytest.raises(AgentHubError) as error:
                if operation == "finalize":
                    await service.finalize_experiment(late, **scope)
                else:
                    await service.add_variant(late, **binding, label="late", ordinal=1)
            assert error.value.code == "EVALUATION_EXPERIMENT_IMMUTABLE"
            assert error.value.status_code == 409
            if operation == "dirty_add":
                assert cached.description == "unflushed" and cached in late.dirty
            else:
                assert cached.status == "READY"
            await late.rollback()

        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            group.create_task(compete())
            await _wait_for_blocked_session(winner, pid)
            ready = await service.finalize_experiment(winner, **scope)
            frozen_hash = ready.spec_hash

        stored = await late.get(EvaluationExperiment, experiment_id)
        assert stored.status == "READY" and stored.description == "original"
        assert stored.spec_hash == frozen_hash
        labels = await late.scalars(
            select(EvaluationExperimentVariant.label).where(
                EvaluationExperimentVariant.experiment_id == experiment_id
            )
        )
        assert labels.all() == [v["label"] for v in stored.spec_json["variants"]] == ["original"]
        await service.verify_ready_bindings(late, stored)
