import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.worker.tasks import evaluation as worker
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver, CaseExecutionObservation
from packages.evaluation.judge import (
    JUDGE_OBSERVATION_KEY,
    AnswerQualityJudge,
    judge_profile_from_manifest,
    judge_profile_to_plan,
)
from packages.evaluation.judge_billing import KEY, combine_judge_billing, judge_prices
from packages.evaluation.scoring.judge_v2 import bind_profile_judge, judge_value
from tests.unit.test_interactive_layer2 import setup_slot as setup_slot


@pytest.fixture
def configured(setup_slot, monkeypatch):
    args = setup_slot
    factory = args["session_factory"]
    price = factory.return_value.__aenter__.return_value.scalar.return_value
    gateway = args["gateway_factory"].return_value
    monkeypatch.setattr(worker, "_production_model_gateway", args["gateway_factory"])
    manifest = args["config"]["judge"]
    profile = judge_profile_from_manifest(manifest)
    scorers = [
        {
            "id": kind,
            "type": kind,
            "version": "v2",
            "role": "QUALITY",
            "judge_identity_hash": profile.identity_hash,
        }
        for kind in ["SEMANTIC_JUDGE", "GROUNDEDNESS"]
    ]
    manifest = bind_profile_judge(manifest, {"scorers": scorers})
    gateway.generate_resolved.return_value = replace(
        gateway.generate_resolved.return_value,
        content=json.dumps(
            {
                "scores": {d.name: 4 for d in profile.rubric.dimensions},
                "rationale": "private rationale",
            }
        ),
    )
    client = worker._SessionScopedJudgeClient(
        factory, None, args["context"], judge_profile_to_plan(profile, price.workspace_id), price
    )
    judge = AnswerQualityJudge(profile, client, scoring_manifest=manifest)
    driver = AgentRuntimeEvaluationDriver(None, None, judge=judge)
    item = SimpleNamespace(
        id=uuid4(),
        input={"query": "synthetic query"},
        expected={"answer": "synthetic answer", "evidence": ["evidence"]},
    )
    return gateway, driver, item, scorers, price


def case(observation):
    return CaseExecutionObservation(
        observation=observation,
        cost_amount=Decimal("0.1"),
        cost_currency="CNY",
        input_tokens=5,
        output_tokens=1,
        total_tokens=6,
        cached_tokens=0,
    )


@pytest.mark.asyncio
async def test_frozen_worker_scores_once_and_prices_separately(configured):
    gateway, driver, item, scorers, _ = configured
    observed = {
        "observed_agent_status": "SUCCEEDED",
        "output_hash": canonical_json_hash("response"),
    }
    result = await driver._score_answer(item, "response", observed)
    gateway.generate_resolved.assert_awaited_once()
    assert gateway.generate_resolved.await_args.args[1].primary.max_tokens == 128
    assert result[JUDGE_OBSERVATION_KEY]["status"] == "SCORED"
    assert [judge_value(s, item, result) for s in scorers] == [1, 1]
    assert "private rationale" not in str(result) and "synthetic query" not in str(result)
    again = await driver._score_answer(item, "response", result)
    assert again == result
    gateway.generate_resolved.assert_awaited_once()
    combined = combine_judge_billing(case(result))
    assert (combined.input_tokens, combined.output_tokens, combined.cached_tokens) == (105, 21, 10)
    assert combined.total_tokens == 126
    assert combined.cost_amount == Decimal("0.10027000")
    assert combined.aggregate_billing_complete and combined.aggregate_tokens_complete
    mixed = combine_judge_billing(replace(case(result), cost_currency="USD"))
    assert mixed.cost_amount is None and mixed.aggregate_tokens_complete


@pytest.mark.asyncio
async def test_judge_missing_prices_and_concurrent_case_isolation(configured):
    gateway, driver, item, _, _ = configured
    driver.judge.client.price = None
    obs = {"observed_agent_status": "SUCCEEDED"}
    results = await asyncio.gather(*(driver._score_answer(item, "answer", obs) for _ in range(3)))
    assert gateway.generate_resolved.await_count == 3
    assert all(len(r[KEY]) == 1 for r in results)
    combined = combine_judge_billing(case(results[0]))
    assert combined.cost_amount is None and not combined.aggregate_billing_complete
    assert combined.total_tokens == 126 and combined.aggregate_tokens_complete
    gateway.generate_resolved.side_effect = TimeoutError()
    failed = combine_judge_billing(case(await driver._score_answer(item, "answer", obs)))
    assert failed.cost_amount is None and failed.total_tokens is None
    assert not failed.aggregate_tokens_complete


@pytest.mark.asyncio
async def test_failed_run_and_oversize_judge_input_cannot_dispatch(configured):
    gateway, driver, item, _, _ = configured
    await driver._score_answer(item, "retained answer", {"observed_agent_status": "FAILED"})
    await driver._score_answer(item, "ab " * 100000, {"observed_agent_status": "SUCCEEDED"})
    gateway.generate_resolved.assert_not_called()


@pytest.mark.asyncio
async def test_price_order_hash_and_tenant_are_verified(configured):
    _, driver, _, _, price = configured
    profiles = [driver.judge.profile]
    session = AsyncMock()
    session.scalar.return_value = price
    workspace = price.workspace_id
    prices, refs = await judge_prices(session, workspace, profiles, ids=[price.id])
    assert prices == [price]
    assert (await judge_prices(session, workspace, profiles, frozen=refs))[1] == refs
    for stale in [
        [],
        [{**refs[0], "pricing_hash": "0" * 64}],
        [{**refs[0], "judge_identity_hash": "x"}],
    ]:
        with pytest.raises(AgentHubError):
            await judge_prices(session, workspace, profiles, frozen=stale)
    with pytest.raises(AgentHubError):
        await judge_prices(session, uuid4(), profiles, frozen=refs)
