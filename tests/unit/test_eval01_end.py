"""Offline production boundaries for interactive V3."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.routes import evaluation as api
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import runner
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.interactive_layer2 import KEY, evaluate_slot
from packages.evaluation.judge import judge_profile_from_manifest
from packages.evaluation.metrics import EvaluatorRegistry
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.reproducibility import default_evaluator_manifest
from tests.unit.test_interactive_layer2 import setup_slot as setup_slot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,pricing", [("interactive-v3", True), ("v2", True), ("interactive-v3", False)]
)
async def test_create_slot_experiment(setup_slot, monkeypatch, version, pricing):
    snapshot = setup_slot[
        "session_factory"
    ].return_value.__aenter__.return_value.scalar.return_value
    profile = judge_profile_from_manifest(setup_slot["config"]["judge"])
    profile_id = uuid4()
    context = SimpleNamespace(
        permissions={EVALUATION_MANAGE},
        workspace_id=str(snapshot.workspace_id),
        user_id=str(uuid4()),
    )
    dataset = SimpleNamespace(
        id=uuid4(), status="PUBLISHED", content_hash="b" * 64, schema_version="v1"
    )
    payload = api.EvaluationExperimentCreateRequest(
        name="offline",
        dataset_version_id=dataset.id,
        split="DEV",
        purpose="DEVELOPMENT",
        execution_policy_version_id=uuid4(),
        interactive_version=version,
        interactive_slot_profile_id=profile_id,
        interactive_slot_pricing_id=snapshot.id if pricing else None,
    )
    session = MagicMock(spec=AsyncSession)
    # No scripted scenario ID and no unsupported cases in this interactive split.
    session.scalar.side_effect = [dataset, 1, False, False, snapshot, None, False]
    build = MagicMock()
    build.get_build_sha.return_value = "a" * 40
    service = api.ExperimentService(build)
    monkeypatch.setattr(api, "ExperimentService", lambda: service)
    freeze = AsyncMock(side_effect=lambda s, c, p: profile if p == profile_id else None)
    monkeypatch.setattr(api, "_freeze_judge_profile", freeze)
    monkeypatch.setattr(api, "_experiment_responses", AsyncMock(return_value=["ok"]))
    call = api.create_experiment(snapshot.workspace_id, payload, context, session)
    if version == "v2" or not pricing:
        with pytest.raises(AgentHubError) as error:
            await call
        assert error.value.code == "INTERACTIVE_LAYER2_INVALID"
        session.commit.assert_not_awaited()
        return
    assert await call == "ok"
    preflight = session.scalar.await_args.args[0].compile()
    assert "EXISTS" in str(preflight) and "FACT_VERIFICATION" in preflight.params.values()
    freeze.assert_any_await(session, context, profile_id)
    manifest = session.add.call_args.args[0].evaluator_manifest
    assert manifest[KEY] == setup_slot["config"]
    assert manifest["evaluator_versions"]["interactive-evaluator"] == version


@pytest.mark.asyncio
async def test_fenced_agent_pricing_then_slot_and_historical_metrics(setup_slot, monkeypatch):
    case_id = uuid4()
    setup_slot["observation"]["interactive_case_id"] = str(case_id)
    receipt = await evaluate_slot(**setup_slot)
    result = runner.CaseExecutionObservation(
        observation={**setup_slot["observation"], KEY: receipt},
        input_tokens=10,
        output_tokens=10,
        cached_tokens=2,
        total_tokens=20,
    )
    variant = MagicMock(id=uuid4())
    session = MagicMock(spec=AsyncSession)
    session.scalar.side_effect = [variant.id, variant, MagicMock()] * 2
    session.execute.return_value.rowcount = 1
    plan = SimpleNamespace(chain=[object()], retry_policy=SimpleNamespace(max_attempts=1))
    monkeypatch.setattr(
        runner, "parse_frozen_agent_spec", lambda *a, **kw: SimpleNamespace(model_plan=plan)
    )
    monkeypatch.setattr(runner, "pricing_snapshot_ids_from_metadata", MagicMock())
    monkeypatch.setattr(runner, "validate_frozen_pricing_chain", MagicMock())
    price = SimpleNamespace(
        currency="CNY",
        input_price_per_1m=Decimal(10),
        cached_input_price_per_1m=Decimal(5),
        output_price_per_1m=Decimal(20),
    )
    monkeypatch.setattr(runner, "load_pricing_snapshots", AsyncMock(return_value=[price]))

    async def complete():
        assert await runner.ExperimentRunner(MagicMock()).complete_case(
            session,
            case_id=case_id,
            observation=result,
            run_id=uuid4(),
            owner="worker",
            generation=1,
        )
        return session.execute.await_args.args[0].compile().params

    values = await complete()
    assert values["cost_amount"] == Decimal("0.00029000") + Decimal(receipt["cost_amount"])
    assert values["total_tokens"] == 140 and values["cached_tokens"] == 12
    assert values["observation"]["aggregate_billing_complete"]
    manifest = default_evaluator_manifest(interactive_version="interactive-v3")
    manifest[KEY] = setup_slot["config"]
    service = EvaluationMetricsService(
        EvaluatorRegistry().for_manifest(manifest), manifest=manifest
    )
    item = SimpleNamespace(id=uuid4(), category="INTERACTIVE", expected=setup_slot["expected"])
    case = SimpleNamespace(id=case_id, **values)

    def success():
        return service._variant_metrics([(case, item, variant)])["task_success"]["value"]

    original = json.dumps(case.observation)
    assert success() == 1
    assert json.dumps(case.observation) == original
    for field, value in [
        ("cost_amount", "0"),
        ("request_sha256", "f" * 64),
        ("binding", ""),
        ("usage", {}),
        ("judgment", {}),
    ]:
        case.observation = json.loads(original)
        case.observation[KEY][field] = value
        assert success() is None
    case.observation = json.loads(original)
    case.observation["interactive_evidence"]["final_reply"] = "changed"
    assert success() is None
    result.observation[KEY] = {"status": "UNRESOLVED"}
    unknown = await complete()
    assert unknown["total_tokens"] is unknown["cost_amount"] is None
    assert not unknown["observation"]["aggregate_billing_complete"]
    assert unknown["observation"]["cost_status"] != "KNOWN"
    setup_slot["gateway_factory"].return_value.generate_resolved.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", [False, True])
async def test_saved_case_rescore_without_dispatch(setup_slot, tamper):
    case_id, variant_id = uuid4(), uuid4()
    setup_slot["observation"]["interactive_case_id"] = str(case_id)
    receipt = await evaluate_slot(**setup_slot)
    if tamper:
        receipt["usage"]["total_tokens"] += 1
    observation = json.loads(json.dumps({**setup_slot["observation"], KEY: receipt}))
    case = SimpleNamespace(
        id=case_id,
        experiment_variant_id=variant_id,
        repetition_index=0,
        observation=observation,
        status="SUCCEEDED",
        failure_code=None,
    )
    item = SimpleNamespace(
        id=uuid4(), case_key="S02", category="INTERACTIVE", expected=setup_slot["expected"]
    )
    manifest = default_evaluator_manifest(interactive_version="interactive-v3")
    manifest[KEY] = setup_slot["config"]
    session = MagicMock(spec=AsyncSession)
    source = SimpleNamespace(
        profile_version_id=None,
        id=uuid4(),
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        repetitions=1,
    )
    scoring = SimpleNamespace(
        state="PENDING",
        source_experiment_run_id=source.id,
        profile_version_id=None,
        evidence_snapshot_hash=canonical_json_hash([]),
        method_version="legacy-v1",
    )
    spec = {"evaluator_manifest": manifest}
    source.experiment_spec_hash = canonical_json_hash(spec)
    source.status = "SUCCEEDED"
    experiment = SimpleNamespace(
        evaluator_manifest=manifest, spec_json=spec, spec_hash=source.experiment_spec_hash
    )
    session.scalar.side_effect = [scoring, source, experiment, 1]
    session.scalars.side_effect = [[], [variant_id]]
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(case, item)]
    result = await ScoringRunService(session).execute_rescore(
        workspace_id=uuid4(), scoring_run_id=uuid4()
    )
    assert result.metrics_snapshot["task_success_count"] == int(not tamper)
    assert "_interactive_v3_trusted_judgment" not in observation
    setup_slot["gateway_factory"].return_value.generate_resolved.assert_awaited_once()
