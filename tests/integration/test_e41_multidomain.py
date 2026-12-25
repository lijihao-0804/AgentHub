"""A mixed DEV manifest does not grant one case access to its sibling's fixture."""

from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity, InteractiveLifecycle
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    InteractiveEpisode,
)
from packages.evaluation.runner import ExperimentRunner
from scripts.eval41_trials import trial_item
from tests.integration.test_e41_business_fixture import db_resources, migrated_database, pytestmark
from tests.support.ae6b_lifecycle import create_interactive_driver_experiment
from tests.unit.test_e41_trial_publication import BINDING, DOMAINS

__all__ = ["db_resources", "migrated_database", "pytestmark"]


async def _check_case(factory, identity, item, experiment_id):
    lifecycle = InteractiveLifecycle(factory)
    data = item.input
    ref = data["environment_ref"]
    (other,) = DOMAINS.keys() - {ref}
    hashes = dict(
        input_hash=canonical_json_hash(data),
        policy_hash=canonical_json_hash(data["simulator"]["triggers"]),
    )
    with pytest.raises(AgentHubError) as wrong:
        await lifecycle.reserve(identity, seed=0, fixture_ref=other, **hashes)
    assert wrong.value.code == "INTERACTIVE_EPISODE_CONFIGURATION_CONFLICT"
    async with factory() as session:
        assert await session.get(InteractiveEpisode, identity.case_id) is None

    episode = await lifecycle.reserve(identity, seed=0, fixture_ref=ref, **hashes)
    assert episode.fixture_ref == ref
    assert {"kind": episode.env_kind, "version": episode.env_version} == BINDING
    fixture = ENVIRONMENTS.create(
        factory,
        workspace_id=identity.workspace_id,
        environment_ref=ref,
        sandbox_workspace_ids={identity.workspace_id},
    ).for_case(identity)
    with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
        fixture.configure(
            data=data, assertions=item.expected["assertions"], experiment_id=experiment_id
        )
    await lifecycle.create_fixture(identity)
    await lifecycle.terminate(identity, reason="isolation_checked")
    assert await lifecycle.cleanup(identity) == "TEARDOWN_COMPLETE"


@pytest.mark.asyncio
async def test_published_domains_share_a_manifest_but_cannot_swap_fixtures(db_resources):
    _, factory = db_resources
    rows = [trial_item(cases()[0], ordinal=i) for i, cases in enumerate(DOMAINS.values())]
    setup = await create_interactive_driver_experiment(factory, items=rows, sandbox_writes=True)
    run = setup.run
    assert (run.split, run.purpose) == ("DEV", "DEVELOPMENT")
    runner = ExperimentRunner(factory)
    owner = uuid4().hex
    seen = set()
    async with factory() as session:
        version = await session.get(EvaluationDatasetVersion, run.dataset_version_id)
        assert version.status == "PUBLISHED"
        experiment = await session.get(EvaluationExperiment, run.experiment_id)
        bindings = {ref: BINDING for ref in DOMAINS}
        assert experiment.spec_json["evaluator_manifest"]["interactive_environments"] == bindings
        assert experiment.evaluator_manifest["interactive_environments"] == bindings
        assert await runner.prepare_run(session, run_id=run.id) == len(rows)
        assert await runner.claim_run(session, run_id=run.id, owner=owner, lease_seconds=120)
        for _ in rows:
            case = await runner.claim_case(session, run_id=run.id, owner=owner)
            assert case is not None
            item = await session.get(EvaluationDatasetItem, case.dataset_item_id)
            row = rows[item.ordinal]
            assert item.input == row["input"]
            assert item.expected == row["expected"]
            for field in ("answers", "evidence"):
                assert len(item.expected["assertions"][field]) == 5
            seen.add(item.input["environment_ref"])
            identity = CaseExecutionIdentity(
                workspace_id=run.workspace_id,
                run_id=run.id,
                case_id=case.id,
                variant_id=case.experiment_variant_id,
                item_id=item.id,
                repetition_index=case.repetition_index,
                owner=owner,
                generation=case.lease_generation,
            )
            await _check_case(factory, identity, item, run.experiment_id)
        assert seen == DOMAINS.keys()
        assert await runner.cancel(session, run_id=run.id)
        assert await runner._finish_run(
            session, run_id=run.id, owner=owner, generation=identity.generation
        )
