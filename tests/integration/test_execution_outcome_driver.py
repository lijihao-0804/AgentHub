"""Synthetic ASGI publication -> queued DEV run -> native interactive driver -> PG metrics.

The runner executes in-process, not through a Celery broker. Only the model is scripted.
"""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationMetricResult,
    InteractiveEpisodeTurn,
)
from packages.evaluation.runner import ExperimentRunner
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage
from packages.tools.runtime import ToolRuntime
from tests.integration import test_m7c_experiment_runner as pg
from tests.integration.test_ae6b_interactive_driver import _interactive_driver
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _calculator_spec, _seed
from tests.integration.test_m7b_experiments import _manager_context, _pricing
from tests.support.ae6b_lifecycle import InteractiveExperimentSetup, interactive_item

db_factory = pg.db_factory
migrated_database = pg.migrated_database
pytestmark = [*pg.pytestmark, pytest.mark.asyncio]

KEY = "execution-outcome-evaluator"
VERSION = "execution-outcome-v1"
RECALL = "verified_execution_recall"
MET = "execution_contract_met"
SUBSEQUENT = "matched_subsequent_success_rate"
OUTCOMES = {RECALL, MET, SUBSEQUENT}
BUILD = StaticBuildIdentityProvider("d" * 40)
A = "13 + 8"
B = "19 - 7"
BAD = "11 / 0"


def _target(expression, **scope):
    return {
        "tool": "calculator",
        "arguments_hash": canonical_json_hash({"expression": expression}),
        **scope,
    }


def _item(required=None):
    item = interactive_item(
        f"outcome-{uuid4().hex}", assertions={"ticket_count": 0, "min_turns": 2}
    )
    item["input"]["task"] = f"Resolve synthetic support request {uuid4().hex}."
    if required is not None:
        item["expected"]["execution_contract"] = {"version": VERSION, "required": required}
    return item


async def _publication(factory, settings, items, *, invalid=False):
    async with factory() as session:
        base = await _seed(session, label=uuid4().hex, tool_spec=_calculator_spec())
    app = create_app(settings)
    app.state.db_session_factory = factory
    path = f"/api/v1/workspaces/{base['workspace_id']}/evaluation/datasets"
    async with _client(app, base["user"].id, settings) as client:
        dataset = await client.post(path, json={"name": f"synthetic-{uuid4().hex}"})
        assert dataset.status_code == 201, dataset.text
        versions = f"{path}/{dataset.json()['id']}/versions"
        if invalid:
            for required in (
                [],
                [_target(A, turn_index=True)],
                [_target(A, turn_index=10)],
                [_target(A, surplus=1)],
                [_target(A)] * 33,
                [dict(_target(A), arguments_hash="A" * 64)],
                [dict(_target(A), tool="bad\nname")],
            ):
                refused = await client.post(versions, json={"items": [_item(required)]})
                assert refused.status_code == 422, refused.text
                assert refused.json()["error"]["code"] == "EVALUATION_DATASET_INVALID"
        draft = await client.post(versions, json={"items": items})
        assert draft.status_code == 201, draft.text
        published = await client.post(f"{versions}/{draft.json()['id']}/publish")
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "PUBLISHED"
        assert published.json()["id"] == draft.json()["id"]
        return base, UUID(published.json()["id"])


async def _queued(factory, settings, item):
    base, version = await _publication(factory, settings, [item])
    context = _manager_context(base)
    service = ExperimentService(BUILD)
    async with factory() as session:
        pricing = await _pricing(session, base)
        experiment = await service.create_experiment(
            session,
            context=context,
            name=uuid4().hex,
            description=None,
            dataset_version_id=version,
            split="DEV",
            purpose="DEVELOPMENT",
        )
        variant = await service.add_variant(
            session,
            context=context,
            experiment_id=experiment.id,
            label="native",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=pricing.id,
            ordinal=0,
        )
        await service.finalize_experiment(session, context=context, experiment_id=experiment.id)
        run, _ = await service.create_run(session, context=context, experiment_id=experiment.id)
        assert run.status == "QUEUED"
        stored = (
            await session.scalars(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.dataset_version_id == version
                )
            )
        ).one()
        assert stored.expected == item["expected"]
        return InteractiveExperimentSetup(base, context, run, variant, stored)


async def test_contract_freezes_only_for_selected_split(db_factory):
    # Both records are generated here. No experiment or run opens the other split.
    dev = _item()
    other = dict(_item([_target(B, turn_index=1)]), split="HOLDOUT", ordinal=1)
    base, version = await _publication(
        db_factory, Settings(testing=True), [dev, other], invalid=True
    )
    async with db_factory() as session:
        experiment = await ExperimentService(BUILD).create_experiment(
            session,
            context=_manager_context(base),
            name=uuid4().hex,
            description=None,
            dataset_version_id=version,
            split="DEV",
            purpose="DEVELOPMENT",
        )
        assert KEY not in experiment.evaluator_manifest["evaluator_versions"]


def _gateway(expressions):
    responses = []
    # The fixture has a token cap. Unknown usage would stop the episode after turn zero.
    usage = ModelUsage(input_tokens=8, output_tokens=4, total_tokens=12, cached_tokens=0)
    for index, expression in enumerate(expressions):
        responses.append(
            ModelResponse(
                content="",
                provider="fake",
                model="frozen-model-a",
                usage=usage,
                tool_calls=(ModelToolCall("calculator", {"expression": expression}),),
            )
        )
        responses.append(
            ModelResponse(
                content="Please provide your customer reference."
                if index == 0
                else "Request complete.",
                provider="fake",
                model="frozen-model-a",
                usage=usage,
            )
        )
    return ScriptedGateway(responses)


@pytest.mark.parametrize(
    ("expressions", "required", "recall"),
    [
        # Reserving the first physical success for the pinned requirement is essential.
        pytest.param((A, A), [_target(A), _target(A, turn_index=0)], 1, id="reserve-pinned"),
        # The second calculation succeeds, but it is about a different object.
        pytest.param((A, B), [_target(A), _target(A, turn_index=0)], 0.5, id="one-use-only"),
        pytest.param((A, B), [_target(B, turn_index=0), _target(A, turn_index=1)], 0, id="swapped"),
        # A later success on a different input and Run cannot match the calculator error.
        pytest.param((BAD, B), [_target(BAD), _target(B)], 0.5, id="unrelated-success"),
        pytest.param((A, B), None, None, id="legacy"),
    ],
)
async def test_native_two_turn_execution_outcomes(db_factory, expressions, required, recall):
    settings = Settings(testing=True)
    setup = await _queued(db_factory, settings, _item(required))
    gateway = _gateway(expressions)
    # Mirror apps.worker.tasks.evaluation: an explicitly supplied runtime must
    # receive the same dispatch policy as the agent, even for native READ tools.
    policies = run_policies()
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _session: gateway,
        tool_runtime=ToolRuntime(session_factory=db_factory, tool_policy=policies["tool_policy"]),
        **policies,
    )
    runner = ExperimentRunner(
        db_factory,
        build_identity_provider=BUILD,
        driver=_interactive_driver(db_factory, setup=setup, runtime=runtime),
    )
    run_id = setup.run.id
    await runner.execute(run_id=run_id, owner="execution-outcome-driver", settings=settings)
    assert len(gateway.requests) == 4
    service = EvaluationMetricsService()
    async with db_factory() as session:
        run = await session.get(EvaluationExperimentRun, run_id)
        assert run.status == "SUCCEEDED"
        experiment = await session.get(EvaluationExperiment, run.experiment_id)
        versions = experiment.evaluator_manifest["evaluator_versions"]
        if required is None:
            assert KEY not in versions
        else:
            assert versions[KEY] == VERSION
        case = (
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run_id
                )
            )
        ).one()
        assert case.status == "SUCCEEDED"
        turns = (
            await session.scalars(
                select(InteractiveEpisodeTurn)
                .where(InteractiveEpisodeTurn.case_id == case.id)
                .order_by(InteractiveEpisodeTurn.turn_index)
            )
        ).all()
        assert [t.turn_index for t in turns] == [0, 1]
        assert all(t.dispatch_status == "TERMINAL" and t.agent_run_id for t in turns)
        assert turns[0].agent_run_id != turns[1].agent_run_id
        assert case.observation["stop_reason"] == "goal_met"
        physical = [
            event
            for event in case.observation["execution_evidence"]
            if event["kind"] == "TOOL_EXECUTE"
        ]
        assert [(e["turn_index"], e["tool_identity"], e["arguments_hash"]) for e in physical] == [
            (i, "calculator", canonical_json_hash({"expression": expr}))
            for i, expr in enumerate(expressions)
        ]
        for event, expr in zip(physical, expressions, strict=True):
            if expr == BAD:
                assert event["status"] in {"FAILED", "ERROR"}
                assert event["error_code"] == "CALCULATOR_INVALID_ARGUMENT"
            else:
                assert event["status"] in {"SUCCESS", "SUCCEEDED"}
        materialized = await service.materialize_metrics(
            session, context=setup.context, run_id=run_id
        )

    async with db_factory() as session:
        persisted = await service.get_persisted_metrics(
            session, context=setup.context, run_id=run_id
        )
        assert persisted["metrics_hash"] == materialized["metrics_hash"]
        metrics = persisted["variants"][str(setup.variant.id)]
        assert "causal_recovery_rate" not in metrics
        assert metrics["task_success"]["value"] == 1
        assert metrics["task_success"]["sample_count"] == 1
        rows = (
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.experiment_run_id == run_id,
                    EvaluationMetricResult.metric_name.in_(OUTCOMES),
                )
            )
        ).all()
        if required is None:
            assert not rows and OUTCOMES.isdisjoint(metrics)
            return
        assert all(row.evaluator_version == VERSION for row in rows)
        variant = {row.metric_name: row for row in rows if row.dimension == "VARIANT"}
        assert set(variant) == OUTCOMES
        assert metrics[SUBSEQUENT]["evaluator_version"] == VERSION
        for name, value in ((RECALL, recall), (MET, int(recall == 1))):
            assert variant[name].status == "AVAILABLE"
            assert variant[name].value == metrics[name]["value"] == value
            assert variant[name].sample_count == 1
        if BAD in expressions:
            assert variant[SUBSEQUENT].status == "AVAILABLE"
            assert variant[SUBSEQUENT].value == metrics[SUBSEQUENT]["value"] == 0
        else:
            assert variant[SUBSEQUENT].status == "NOT_APPLICABLE"
            assert variant[SUBSEQUENT].value is None and metrics[SUBSEQUENT]["value"] is None
