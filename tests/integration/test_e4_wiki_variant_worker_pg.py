from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.models import Agent, AgentWikiBinding
from packages.agent_runtime.publish import AgentPublishService
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentRun
from packages.evaluation.runner import ExperimentRunner
from tests.integration.test_m7b_experiments import (
    _item,
    _manager_context,
    _pricing,
    _published_version,
)
from tests.integration.test_m7b_experiments import (
    db_factory as db_factory,
)
from tests.integration.test_m7b_experiments import (
    migrated_database as migrated_database,
)
from tests.integration.test_m7b_experiments import (
    pytestmark as experiment_marks,
)
from tests.integration.test_m7c_experiment_runner import _CountingDriver
from tests.integration.test_wiki_native_tool import _publish_wiki
from tests.support.wiki import seed_wiki

pytestmark = experiment_marks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "split,mode", [("DEV", None), ("DEV", "PINNED"), ("DEV", "LATEST"), ("HOLDOUT", "LATEST")]
)
async def test_frozen_wiki_worker_and_exposure_timing(db_factory, monkeypatch, split, mode):
    owner, kb, profile, _ = await seed_wiki(db_factory)
    base = {"context": owner}
    context = _manager_context(base)
    build = StaticBuildIdentityProvider("4" * 40)
    service = ExperimentService(build)
    holdout = split == "HOLDOUT"
    expected = []
    if mode:
        publication = await _publish_wiki(db_factory, owner, kb, profile)
        expected = [
            {
                "knowledge_base_id": str(kb),
                "binding_mode": mode,
                "wiki_publication_id": str(publication.id),
                "publication_hash": publication.content_hash,
            }
        ]
    async with db_factory() as session:
        agent = Agent(
            workspace_id=UUID(owner.workspace_id),
            name=f"e4-{uuid4().hex}",
            system_prompt="Answer from evidence.",
            model_profile_id=profile,
        )
        session.add(agent)
        await session.flush()
        if mode:
            session.add(
                AgentWikiBinding(
                    workspace_id=agent.workspace_id,
                    agent_id=agent.id,
                    knowledge_base_id=kb,
                    binding_mode=mode,
                    wiki_publication_id=publication.id if mode == "PINNED" else None,
                    publication_hash=publication.content_hash if mode == "PINNED" else None,
                )
            )
        await session.commit()
        version = await AgentPublishService().publish(session, context, agent.id)
        latest = AsyncMock(side_effect=AssertionError("LATEST resolved after publication"))
        monkeypatch.setattr(AgentPublishService, "_latest_publishable_wiki", latest)
        _, dataset = await _published_version(
            session, base, items=[_item("e4", split=split, ordinal=0)]
        )
        price = await _pricing(session, base, model="wiki-fake-model")
        experiment = await service.create_experiment(
            session,
            context=context,
            name=f"wiki-{uuid4().hex}",
            description=None,
            dataset_version_id=dataset.id,
            split=split,
            purpose="HOLDOUT_VALIDATION" if holdout else "DEVELOPMENT",
            budget_policy={"holdout_max_exposures": 1} if holdout else None,
        )
        keys = dict(context=context, experiment_id=experiment.id)
        variant = await service.add_variant(
            session,
            **keys,
            label="candidate",
            ordinal=0,
            agent_version_id=version.id,
            pricing_snapshot_id=price.id,
        )
        assert variant.effective_wiki_publications == expected
        await service.finalize_experiment(session, **keys)
        assert await service.holdout_exposure_count(session, **keys) == 0
        run, exposure = await service.create_run(session, **keys)
        assert exposure == (1 if holdout else None)
        assert run.status == "QUEUED"

    async with db_factory() as session:
        assert await service.holdout_exposure_count(session, **keys) == int(holdout)
    driver = _CountingDriver()
    runner = ExperimentRunner(db_factory, driver=driver, build_identity_provider=build)
    await runner.execute(run_id=run.id, owner="e4-worker", settings=Settings(testing=True))
    async with db_factory() as session:
        stored = await session.get(EvaluationExperimentRun, run.id)
        assert stored.status == "SUCCEEDED"
        assert [call[0] for call in driver.calls] == [variant.id]
        assert await service.holdout_exposure_count(session, **keys) == int(holdout)
        [historical] = await service.list_variants(session, **keys)
        assert historical.effective_wiki_publications == expected
        assert historical.variant_hash == variant.variant_hash
        latest.assert_not_awaited()
