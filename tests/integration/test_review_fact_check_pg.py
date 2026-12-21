"""E5: run the original SciFact import and replay its persisted evidence under both scorers."""

import json
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.benchmarks.importing import dataset_items_from_benchmark
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history import ScoringRunService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationMetricResult,
)
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration import test_eval_benchmark_import_v26d as benchmark
from tests.integration.test_eval_rescore_execution_p3 import _evidence_hash
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m7b_experiments import _manager_context, _pricing, _published_version

db_factory = benchmark.db_factory
migrated_database = benchmark.migrated_database
pytestmark = benchmark.pytestmark

BUILD = "e5" * 20
SAMPLE = {"id": "2", "claim": "water is wet", "label": "SUPPORT"}
CONTROL = {
    "id": "3",
    "claim": "The sample contains copper.",
    "evidence": ["The assay detected copper in specimen CX-17."],
    "label": "SUPPORT",
}


async def _publish_profile(session, base, version):
    profiles = EvaluationProfileService(session)
    # The original template omitted version. It must continue to resolve to v1.
    legacy = {"id": "label", "type": "FACT_VERIFICATION", "role": "REQUIRED"}
    config = (
        {"scorers": [legacy], "quality_weights": {}}
        if version == "v1"
        else get_template("FACT_VERIFICATION")
    )
    draft = await profiles.create_draft(
        workspace_id=base["workspace_id"],
        created_by=base["user"].id,
        name=f"fact-{version}-{uuid4().hex}",
        config=config,
    )
    return await profiles.publish(workspace_id=base["workspace_id"], version_id=draft.id)


async def _replay(factory, run, profile, version, expected):
    async with factory() as session:
        scoring = ScoringRunService(session)
        queued = await scoring.create_rescore(
            workspace_id=run.workspace_id,
            source_experiment_run_id=run.id,
            method_version="profile-v1",
            created_by=run.created_by,
            evidence_snapshot_hash=await _evidence_hash(session, run.workspace_id, run.id),
            profile_version_id=profile.id,
            profile_hash=profile.profile_hash,
        )
        await session.commit()
    async with factory() as session:
        completed = await ScoringRunService(session).execute_rescore(
            workspace_id=run.workspace_id, scoring_run_id=queued.id
        )
        await session.commit()
        assert completed.state == "COMPLETED"
        snapshot = completed.metrics_snapshot
        assert snapshot["profile_hash"] == profile.profile_hash
        assert snapshot["execution_coverage"] == snapshot["score_coverage"] == 1
        trials = snapshot["trial_snapshot"]["trials"]
        assert len(trials) == len(expected)
        actual = {}
        for trial in trials:
            (score,) = trial["scorers"]
            assert score["type"] == "FACT_VERIFICATION" and score["version"] == version
            assert score["status"] == trial["task_success"]
            actual[trial["case_key"]] = (score["status"], score["value"])
        assert actual == expected


async def test_scifact_import_runtime_metrics_and_versioned_replay(db_factory):
    items = dataset_items_from_benchmark("scifact", [SAMPLE, CONTROL])
    async with db_factory() as session:
        base = await _seed(session, label=f"fact-{uuid4().hex}")
        context = _manager_context(base)
        _, dataset = await _published_version(session, base, items=items)
        pricing = await _pricing(session, base)
        legacy = await _publish_profile(session, base, "v1")
        current = await _publish_profile(session, base, "v2")
        assert legacy.profile_hash != current.profile_hash
        experiments = ExperimentService(StaticBuildIdentityProvider(BUILD))
        experiment = await experiments.create_experiment(
            session,
            context=context,
            name=f"scifact-{uuid4().hex}",
            description=None,
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
            profile_version_id=current.id,
            budget_policy={"max_concurrency": 1},
        )
        await experiments.add_variant(
            session,
            context=context,
            experiment_id=experiment.id,
            label="fact-check",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=pricing.id,
            ordinal=0,
        )
        await experiments.finalize_experiment(session, context=context, experiment_id=experiment.id)
        run, _ = await experiments.create_run(session, context=context, experiment_id=experiment.id)

    # The second answer intentionally contradicts the supplied evidence.
    gateway = ScriptedGateway(
        [
            ModelResponse(
                content=label,
                provider="fake",
                model="frozen-model-a",
                usage=ModelUsage(
                    input_tokens=20, output_tokens=2, total_tokens=22, cached_tokens=0
                ),
            )
            for label in ("SUPPORTED", "REFUTED")
        ]
    )

    async def context_factory(_run):
        return context

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory, model_gateway_factory=lambda _session: gateway, **run_policies()
        ),
        context_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider(BUILD)
    ).execute(run_id=run.id, owner="fact-worker", settings=Settings(testing=True))
    assert len(gateway.requests) == 2
    first, second = [
        "\n".join(message.content or "" for message in request.messages if message.role == "user")
        for request in gateway.requests
    ]
    # Neither model request may leak the benchmark's reference label.
    assert first == SAMPLE["claim"]
    assert json.loads(second) == {"claim": CONTROL["claim"], "evidence": CONTROL["evidence"]}

    async with db_factory() as session:
        saved = await session.get(EvaluationExperimentRun, run.id)
        assert saved.status == "SUCCEEDED" and saved.git_commit == BUILD
        rows = (
            await session.execute(
                select(EvaluationDatasetItem, EvaluationExperimentCaseResult)
                .join(
                    EvaluationExperimentCaseResult,
                    EvaluationExperimentCaseResult.dataset_item_id == EvaluationDatasetItem.id,
                )
                .where(EvaluationExperimentCaseResult.experiment_run_id == run.id)
                .order_by(EvaluationDatasetItem.ordinal)
            )
        ).all()
        assert len(rows) == 2
        for (item, case), source, label in zip(
            rows, (SAMPLE, CONTROL), ("SUPPORTED", "REFUTED"), strict=True
        ):
            assert item.source_provenance["benchmark_source"] == "scifact"
            assert item.input["claim"] == source["claim"]
            assert item.expected == {"label": "SUPPORT"}
            assert case.status == case.observed_agent_status == "SUCCEEDED"
            assert case.agent_run_id is not None and case.observation["fact_label"] == label
        await EvaluationMetricsService().materialize_metrics(
            session, context=context, run_id=run.id
        )
        metric = (
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.experiment_run_id == run.id,
                    EvaluationMetricResult.dimension == "PROFILE",
                    EvaluationMetricResult.metric_name == "profile_task_success_rate",
                )
            )
        ).one()
        assert metric.status == "AVAILABLE" and metric.value == Decimal("0.5")

    # Old exact matching must still distinguish SUPPORT from SUPPORTED. Replaying
    # that profile must not rewrite evidence used by the frozen current profile.
    await _replay(
        db_factory, run, legacy, "v1", {"scifact:2": ("FAIL", 0), "scifact:3": ("FAIL", 0)}
    )
    await _replay(
        db_factory, run, current, "v2", {"scifact:2": ("PASS", 1), "scifact:3": ("FAIL", 0)}
    )
    assert len(gateway.requests) == 2
