"""PostgreSQL registration does not grant access to a synthetic refund store."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.worker.tasks import evaluation as worker
from packages.agent_runtime.models import AgentRun
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environments import ENVIRONMENTS, business
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity, InteractiveLifecycle
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisode,
    InteractiveEpisodeTurn,
)
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.tool_trial_budget import (
    REFUND_ENVIRONMENT,
    REFUND_ENVIRONMENT_VERSION,
    REFUND_OPERATIONS,
    REFUND_PROTOCOL_VERSION,
    SYNTHETIC_MODEL,
    admit_tool_trial,
)
from packages.tools.models import Customer, Ticket
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_trials import trial_item
from tests.integration.test_case_budget_ledger import db_resources, migrated_database, pytestmark
from tests.support.ae6b_lifecycle import create_interactive_driver_experiment

__all__ = ["db_resources", "migrated_database", "pytestmark"]


async def _trial(factory, *, sandbox_writes=True):
    return await create_interactive_driver_experiment(
        factory, items=[trial_item(refund_cases()[0])], sandbox_writes=sandbox_writes
    )


def _forbidden(*args, **kwargs):
    pytest.fail("An unbound trial must not reach storage or a model gateway")


@pytest.mark.asyncio
async def test_registered_episode_cannot_reopen_after_trial_scope_exits(db_resources, tmp_path):
    _, factory = db_resources
    setup = await _trial(factory)
    run, data = setup.run, setup.item.input
    runner = ExperimentRunner(factory)
    owner = uuid4().hex
    async with factory() as session:
        experiment = await session.get(EvaluationExperiment, run.experiment_id)
        spec = experiment.spec_json
        assert spec["runtime"]["execution_policy"] == {
            "version_id": str(run.execution_policy_version_id),
            "mode": "SANDBOX",
            "policy_hash": policy_version_hash(
                {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
            ),
        }
        assert spec["evaluator_manifest"]["interactive_environments"] == {
            REFUND_ENVIRONMENT: {"kind": "business_fixture", "version": REFUND_ENVIRONMENT_VERSION}
        }
        assert await runner.prepare_run(session, run_id=run.id) == 1
        assert await runner.claim_run(session, run_id=run.id, owner=owner, lease_seconds=120)
        case = await runner.claim_case(session, run_id=run.id, owner=owner)
        assert case is not None
    identity = CaseExecutionIdentity(
        workspace_id=run.workspace_id,
        run_id=run.id,
        case_id=case.id,
        variant_id=case.experiment_variant_id,
        item_id=case.dataset_item_id,
        repetition_index=case.repetition_index,
        owner=owner,
        generation=case.lease_generation,
    )
    lifecycle = InteractiveLifecycle(factory)
    hashes = dict(
        input_hash=canonical_json_hash(data),
        policy_hash=canonical_json_hash(data["simulator"]["triggers"]),
    )
    with pytest.raises(AgentHubError) as legacy:
        await lifecycle.reserve(identity, seed=0, fixture_ref="support_customer", **hashes)
    assert legacy.value.code == "INTERACTIVE_EPISODE_CONFIGURATION_CONFLICT"
    episode = await lifecycle.reserve(identity, seed=0, fixture_ref=REFUND_ENVIRONMENT, **hashes)
    assert episode.fixture_ref == REFUND_ENVIRONMENT
    assert episode.env_kind == "business_fixture"
    assert episode.env_version == REFUND_ENVIRONMENT_VERSION
    with pytest.raises(AgentHubError) as stale:
        await lifecycle.create_fixture(replace(identity, generation=identity.generation + 1))
    assert stale.value.code == "INTERACTIVE_EXECUTION_FENCE_INVALID"

    binding = business.TrialBinding(
        root=tmp_path / "trial",
        workspace_id=run.workspace_id,
        experiment_id=run.experiment_id,
        run_id=run.id,
        inputs=frozenset({hashes["input_hash"]}),
        # Only the persisted arm is opened. No paired model execution in this test.
        variants=frozenset({identity.variant_id, uuid4()}),
        budget=admit_tool_trial(
            environment_ref=REFUND_ENVIRONMENT,
            protocol_version=REFUND_PROTOCOL_VERSION,
            model=SYNTHETIC_MODEL,
            operations=REFUND_OPERATIONS,
            requests_per_turn=1,
        ),
    )
    env = ENVIRONMENTS.create(
        factory,
        workspace_id=run.workspace_id,
        environment_ref=REFUND_ENVIRONMENT,
        sandbox_workspace_ids={run.workspace_id},
    )
    config = dict(
        data=data, assertions=setup.item.expected["assertions"], experiment_id=run.experiment_id
    )
    with business.bind_trial(replace(binding, run_id=uuid4())):
        with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
            env.for_case(identity).configure(**config)
    assert not binding.root.exists()
    with business.bind_trial(binding):
        fixture = env.for_case(identity)
        fixture.configure(**config)
        handle = await fixture.reset(seed=0, fixture_ref=REFUND_ENVIRONMENT)
        assert handle.instance_id == case.id.hex
        assert fixture.snapshot()["effect_count"] == 0
    with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
        env.for_case(identity).configure(**config)
    await lifecycle.terminate(identity, reason="trial_closed")
    await fixture.teardown(handle)
    with pytest.raises(AgentHubError) as closed:
        await lifecycle.create_fixture(identity)
    assert closed.value.code == "INTERACTIVE_CLEANUP_ALREADY_COMPLETE"
    async with factory() as session:
        assert await runner.cancel(session, run_id=run.id)
        assert await runner._finish_run(
            session, run_id=run.id, owner=owner, generation=identity.generation
        )
        assert (await session.get(EvaluationExperimentCaseResult, case.id)).status == "CANCELLED"
        assert (
            await session.get(InteractiveEpisode, case.id)
        ).cleanup_status == "TEARDOWN_COMPLETE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assigned,sandbox_writes,refusal",
    [
        pytest.param(False, True, None, id="outside-sandbox"),
        pytest.param(True, False, "TRIAL_POLICY_REQUIRED", id="read-only-policy"),
        pytest.param(True, True, "TRIAL_NOT_BOUND", id="no-trial-grant"),
    ],
)
async def test_worker_refuses_trial_before_any_effect(
    db_resources, monkeypatch, assigned, sandbox_writes, refusal
):
    _, factory = db_resources
    setup = await _trial(factory, sandbox_writes=sandbox_writes)
    run = setup.run
    settings = Settings(
        _env_file=None,
        testing=True,
        evaluation_case_budget_attestations_path=None,
        evaluation_sandbox_workspace_ids={run.workspace_id} if assigned else set(),
    )
    # The runner redacts PermissionError. Check its cause before settlement so an
    # unrelated preparation failure cannot satisfy the negative control.
    prepare = InteractiveScenarioDriver.prepare
    refusals = []

    async def observe_refusal(self, **kwargs):
        try:
            return await prepare(self, **kwargs)
        except PermissionError as error:
            refusals.append(str(error))
            raise

    monkeypatch.setattr(InteractiveScenarioDriver, "prepare", observe_refusal)
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", run.git_commit)
    monkeypatch.setattr(worker, "_production_model_gateway", _forbidden)
    monkeypatch.setattr(business, "trial_database", _forbidden)
    await worker._execute_experiment_run(run.id, settings=settings, session_factory=factory)
    assert refusals == ([refusal] if refusal else [])
    async with factory() as session:
        assert (await session.get(EvaluationExperimentRun, run.id)).status == "FAILED"
        case = (
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id
                )
            )
        ).one()
        assert case.status == "FAILED" and case.agent_run_id is None
        assert case.failure_code == (
            "EVALUATION_CASE_FAILED" if assigned else "EVALUATION_SANDBOX_REQUIRED"
        )
        assert await session.get(InteractiveEpisode, case.id) is None
        for model in (InteractiveEpisodeTurn, AgentRun, Customer, Ticket):
            assert not await session.scalar(
                select(select(model).where(model.workspace_id == run.workspace_id).exists())
            )
