from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.benchmarks.importing import dataset_items_from_benchmark
from packages.evaluation.datasets.validation import validate_dataset_item
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver, recover_runtime_case
from packages.evaluation.scoring.case_profile import evaluate_profile_case, profile_result_contract
from packages.evaluation.scoring.registry import profile_config_hash
from packages.evaluation.scoring.templates import get_template


def _item(**extra):
    record = {"id": "2", "claim": "water is wet", "label": "SUPPORT", **extra}
    (raw,) = dataset_items_from_benchmark("scifact", [record])
    return SimpleNamespace(**validate_dataset_item(raw), dataset_version_id=uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "prompt", "output", "status", "value"),
    [
        ({}, "water is wet", "SUPPORTED", "PASS", 1.0),
        ({"evidence": []}, "water is wet", "refuted", "FAIL", 0.0),
        (
            {"evidence": "来源"},
            '{"claim":"water is wet","evidence":["来源"]}',
            " support ",
            "PASS",
            1.0,
        ),
        (
            {"evidence": ["b", "a"]},
            '{"claim":"water is wet","evidence":["b","a"]}',
            "CONTRADICT",
            "FAIL",
            0.0,
        ),
        ({}, "water is wet", "SUPPORTED because private text", "INCONCLUSIVE", None),
    ],
)
async def test_scifact_runtime_and_recovery(extra, prompt, output, status, value):
    item = _item(**extra)
    run = SimpleNamespace(
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        execution_policy_version_id=None,
        dataset_version_id=item.dataset_version_id,
        split=item.split,
    )
    variant = SimpleNamespace(
        agent_version_id=uuid4(),
        resolved_spec_hash="a" * 64,
        variant_hash="b" * 64,
        variant_metadata={},
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    agent = AgentRun(
        id=uuid4(),
        workspace_id=run.workspace_id,
        agent_version_id=variant.agent_version_id,
        resolved_spec_hash=variant.resolved_spec_hash,
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
        status="SUCCEEDED",
        final_output=output,
        model_step_count=0,
        tool_call_count=0,
        total_input_tokens=0,
        total_output_tokens=0,
        total_tokens=0,
        total_cached_tokens=0,
    )
    session = AsyncMock()
    session.scalar.side_effect = [
        agent,
        None,
        variant,
        {"evaluator_manifest": {}},
        None,
        variant,
    ]
    session.scalars.return_value = []
    service = MagicMock()
    service.session_factory.return_value.__aenter__.return_value = session
    service.prepare_run = AsyncMock(return_value=agent)
    service.execute_prepared_run = AsyncMock(
        return_value=SimpleNamespace(run_id=agent.id, status=agent.status)
    )
    driver = AgentRuntimeEvaluationDriver(service, AsyncMock(return_value=run))
    prepared = await driver.prepare(run=run, variant=variant, item=item)
    agent.input_text = service.prepare_run.await_args.kwargs["input_text"]
    assert agent.input_text == prompt
    normal = await prepared.execute()
    args = dict(
        session=session,
        run=run,
        case=SimpleNamespace(experiment_variant_id=uuid4()),
        item=item,
        agent_run=agent,
    )
    recovered = await recover_runtime_case(**args)
    config = get_template(item.category)
    for result in (normal, recovered):
        assert "private text" not in str(result.observation)
        assert result.observation.get("fact_label") == (
            output.strip().upper() if value is not None else None
        )
        score = evaluate_profile_case(item, result.observation, config)
        assert (score.status, score.outcomes["label"].value) == (status, value)
    assert item.expected == {"label": "SUPPORT"}
    item.input["evidence"] = ["changed"]
    assert await recover_runtime_case(**args) is None
    service.execute_prepared_run.assert_awaited_once()


@pytest.mark.parametrize("version", [{}, {"version": "v1"}])
def test_frozen_profile_replay_keeps_literal_v1(version):
    item = _item()
    old = {"scorers": [{"id": "label", "type": item.category, "role": "REQUIRED", **version}]}
    new = get_template(item.category)
    assert profile_config_hash(old) != profile_config_hash(new)
    observation = {"fact_label": "SUPPORTED"}
    for config, status, version_id in ((old, "FAIL", "v1"), (new, "PASS", "v2")):
        result = evaluate_profile_case(item, observation, config)
        assert result.status == status
        (receipt,) = profile_result_contract(result)["scorers"]
        assert receipt["version"] == version_id
        assert receipt["implementation"] == f"fact-verification-{version_id}"
        assert receipt["value"] == (0.0 if version_id == "v1" else 1.0)
    assert evaluate_profile_case(item, {"fact_label": "SUPPORT"}, old).status == "PASS"


@pytest.mark.parametrize(
    ("expected", "actual", "status"),
    [
        ("CONTRADICT", "REFUTED", "PASS"),
        ("NOINFO", "NOT_ENOUGH_INFO", "PASS"),
        ("SUPPORTED", "REFUTES", "FAIL"),
        ("UNKNOWN", "UNKNOWN", "INCONCLUSIVE"),
        (True, "TRUE", "INCONCLUSIVE"),
        ("SUPPORT", None, "INCONCLUSIVE"),
    ],
)
def test_v2_scores_only_known_tokens(expected, actual, status):
    item = _item(label=expected)
    result = evaluate_profile_case(item, {"fact_label": actual}, get_template(item.category))
    assert result.status == status


@pytest.mark.parametrize(
    "extra", [{"claim": " "}, {"claim": {"label": "SUPPORT"}}, {"evidence": [{"label": "SUPPORT"}]}]
)
def test_scifact_rejects_annotated_inputs(extra):
    with pytest.raises(ValueError, match="BENCHMARK_SCHEMA_UNSUPPORTED"):
        _item(**extra)


@pytest.mark.parametrize(
    ("field", "value"),
    [("claim", " "), ("evidence", [{"label": "SUPPORT"}]), ("evidence", [""])],
)
def test_native_dataset_ingress_rejects_unexecutable_cases(field, value):
    (raw,) = dataset_items_from_benchmark(
        "scifact", [{"id": "1", "claim": "synthetic", "label": "SUPPORT"}]
    )
    raw["input"][field] = value
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_item(raw)
    assert exc.value.code == "EVALUATION_DATASET_INVALID"
