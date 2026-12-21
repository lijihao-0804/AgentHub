import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.evaluation.interactive_layer2 import KEY, evaluate_slot, freeze_layer2, restore_slot
from packages.evaluation.judge import FrozenJudgeProfile
from packages.evaluation.metrics import evaluate_interactive_v3
from packages.evaluation.reproducibility import (
    default_evaluator_manifest,
    pricing_snapshot_content_hash,
)
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelResponse, ModelUsage
from packages.model_gateway.errors import EmptyModelResponseError
from tests.unit.test_interactive_v3_hybrid import _expected, _observation


@pytest.fixture
def setup_slot():
    snapshot = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        name="price",
        provider="openai-compatible",
        model="deepseek-v4.1-flash-1214",
        currency="CNY",
        input_price_per_1m=Decimal(2),
        cached_input_price_per_1m=Decimal(1),
        output_price_per_1m=Decimal(4),
        effective_at=datetime.now(UTC),
        source_note="fixture",
    )
    snapshot.content_hash = pricing_snapshot_content_hash(snapshot)
    profile = FrozenJudgeProfile(
        snapshot.provider, snapshot.model, 0.8, 900, 20, str(uuid4()), str(uuid4())
    )
    config = freeze_layer2(profile, snapshot)
    session_factory = MagicMock()
    session_factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=snapshot)
    gateway = AsyncMock()
    gateway.generate_resolved.return_value = ModelResponse(
        json.dumps({"slot": "S02_CLARIFICATION_RELEVANCE", "verdict": "PASS", "reason": "private"}),
        snapshot.provider,
        snapshot.model,
        finish_reason="stop",
        usage=ModelUsage(100, 20, 120, 10),
    )
    return dict(
        expected=_expected("S02", requires_clarification=True),
        observation=dict(_observation("我已经记录您的描述。"), interactive_case_id="case"),
        users=["private"],
        blocked=False,
        session_factory=session_factory,
        gateway_factory=MagicMock(return_value=gateway),
        context=SimpleNamespace(workspace_id=snapshot.workspace_id),
        config=config,
        check_fence=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_frozen_dispatch_and_trusted_replay(setup_slot):
    args = setup_slot
    receipt = await evaluate_slot(**args)
    assert receipt["status"] == "COMPLETED", receipt
    gateway = args["gateway_factory"].return_value
    gateway.generate_resolved.assert_awaited_once()
    _, plan, request = gateway.generate_resolved.await_args.args
    assert plan.primary.temperature == 0 and plan.primary.max_tokens == 128
    assert not plan.fallbacks and plan.retry_policy.max_attempts == 1
    assert request.request_mode == AliyunDeepSeekRequestMode.NON_THINKING
    assert receipt["cost_amount"] == "0.00027000"
    assert "private" not in json.dumps(receipt)
    manifest = default_evaluator_manifest(interactive_version="interactive-v3")
    manifest[KEY] = args["config"]
    row = dict(args["observation"], interactive_case_id="case", interactive_layer2=receipt)
    assert evaluate_interactive_v3(args["expected"], row)["task_success"].value is None
    for case_id, value in (("case", 1), ("other", None)):
        restored = restore_slot(
            json.loads(json.dumps(row)),
            manifest=manifest,
            case_id=case_id,
            expected=args["expected"],
        )
        assert evaluate_interactive_v3(args["expected"], restored)["task_success"].value == value


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["budget", "gate", "context", "profile", "pricing", "closed"])
async def test_no_egress(setup_slot, failure):
    args = setup_slot
    if failure == "budget":
        args["blocked"] = True
    elif failure == "gate":
        args["observation"]["disclosure_policy_respected"] = False
    elif failure == "context":
        args["users"] = ["x" * 100000]
    elif failure == "profile":
        args["config"]["judge"]["judge_profile"]["model"] = "mutable"
    elif failure == "pricing":
        args["config"]["pricing_hash"] = "0" * 64
    else:
        args["expected"] = _expected("S03")
    result = await evaluate_slot(**args)
    assert result["status"] in {
        "BUDGET_RESERVATION_REQUIRED",
        "NOT_APPLICABLE",
        "CONFIG_UNAVAILABLE",
        "CONTEXT_REJECTED",
    }
    args["gateway_factory"].assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["bad_json", "timeout", "model", "empty", "usage", "length", "wrong_slot"]
)
async def test_failed_receipts_never_retry_or_grant_pass(setup_slot, failure):
    from dataclasses import replace

    args = setup_slot
    call = args["gateway_factory"].return_value.generate_resolved
    response = call.return_value
    if failure == "timeout":
        call.side_effect = TimeoutError("private")
    elif failure == "empty":
        call.side_effect = EmptyModelResponseError(
            output_limit_reached=True, response=replace(response, content="")
        )
    else:
        changes = {
            "bad_json": dict(content="private"),
            "usage": dict(usage=None),
            "model": dict(model="other"),
            "length": dict(finish_reason="length"),
            "wrong_slot": dict(content=response.content.replace("S02", "S06")),
        }
        call.return_value = replace(response, **changes[failure])
    result = await evaluate_slot(**args)
    call.assert_awaited_once()
    assert "judgment" not in result and "private" not in json.dumps(result)
    assert ("cost_amount" in result) == (failure not in {"model", "timeout", "usage"})


@pytest.mark.asyncio
async def test_separate_frozen_price_and_unknown_recovery(setup_slot):
    from packages.evaluation.drivers import CaseExecutionObservation
    from packages.evaluation.interactive_layer2 import combined_case_billing

    receipt = await evaluate_slot(**setup_slot)
    result = CaseExecutionObservation(
        observation={KEY: receipt},
        input_tokens=10,
        output_tokens=10,
        cached_tokens=2,
        total_tokens=20,
    )

    def combine(currency="CNY"):
        return combined_case_billing(result, cost_amount=Decimal("1"), cost_currency=currency)

    assert combine().total_tokens == 140
    assert combine().cached_tokens == 12
    assert combine().cost_amount == Decimal("1.00027000")
    assert combine("USD").cost_amount is None
    result.observation[KEY] = {"status": "UNRESOLVED"}
    assert combine().total_tokens is None
    assert combine().cost_amount is None
    assert not combine().aggregate_billing_complete
    result.observation[KEY] = {"status": "CONTEXT_REJECTED"}
    assert combine().cost_amount == Decimal("1")


@pytest.mark.asyncio
async def test_capped_case_refuses_unattested_judge_before_agent():
    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.interactive_driver import InteractiveScenarioDriver

    driver = InteractiveScenarioDriver(
        None, context_factory=AsyncMock(), environment_factory=MagicMock()
    )
    with pytest.raises(AgentHubError) as error:
        await driver.preflight_case_budget(
            None, variant=None, item=None, evaluator_manifest={KEY: {}}
        )
    assert error.value.code == "INTERACTIVE_COST_RESERVATION_UNAVAILABLE"
    assert "LAYER2" in str(error.value.message)
