"""Synthetic planner receipts and dispatch boundaries. No provider, database or network."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.evaluation import intent_service as service
from packages.model_gateway.contracts import CostEstimate, ModelResponse, ModelUsage
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from tests.unit.test_eval_intent import _plan

pytestmark = pytest.mark.asyncio


@pytest.fixture
def planner(monkeypatch):
    plan = _plan()
    state = SimpleNamespace(checks=0, sends=0, revoked=False)

    @asynccontextmanager
    async def session():
        yield None

    async def resolve(*args):
        return plan

    async def check():
        state.checks += 1
        await asyncio.sleep(0)
        if state.revoked:
            raise AgentHubError("FORBIDDEN", "Access changed.", 403)

    async def run(generate):
        async def factory():
            return SimpleNamespace(generate_resolved=generate)

        return await service.plan_evaluation(
            context=SimpleNamespace(
                workspace_id=str(plan.primary.workspace_id),
                user_id=str(uuid4()),
                permissions={"agent_run", "workspace_read", "evaluation_manage"},
            ),
            goal="Evaluate citation accuracy",
            choice=None,
            model_profile_id=plan.primary.id,
            session_factory=session,
            generator_factory=factory,
            recheck=check,
        )

    monkeypatch.setattr(service, "_resolve", resolve)
    state.run = run
    return state


async def test_single_dispatch_even_when_guards_overlap(planner):
    async def generate(*args, before_provider_attempt):
        async def send():
            await before_provider_attempt()
            planner.sends += 1

        results = await asyncio.gather(send(), send(), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result
        return ModelResponse("VOICE", "fake", "fake")

    with pytest.raises(AgentHubError) as caught:
        await planner.run(generate)
    assert caught.value.code == "UNKNOWN_OUTCOME"
    assert planner.sends == 1


@pytest.mark.parametrize(
    ("failure", "admit", "code"),
    [
        (QuotaError("internal-marker"), False, "WORKSPACE_QUOTA_UNAVAILABLE"),
        (QuotaError("RATE_LIMITED"), False, "RATE_LIMITED"),
        (QuotaError("RATE_LIMITED"), True, "UNKNOWN_OUTCOME"),
        (ModelAttemptBudgetError("RATE_LIMITED", "internal-marker"), True, "UNKNOWN_OUTCOME"),
        (TimeoutError("internal-marker"), True, "UNKNOWN_OUTCOME"),
        (RuntimeError("internal-marker"), True, "UNKNOWN_OUTCOME"),
        (AgentHubError("internal-marker", "internal-marker", 502), True, "UNKNOWN_OUTCOME"),
        (
            ModelGatewayError(ModelGatewayErrorCode.MODEL_AUTH_FAILED, message="internal-marker"),
            True,
            "MODEL_AUTH_FAILED",
        ),
    ],
)
async def test_attempt_diagnostics(planner, failure, admit, code):
    async def generate(*args, before_provider_attempt):
        if admit:
            await before_provider_attempt()
            planner.sends += 1
        raise failure

    with pytest.raises(AgentHubError) as caught:
        await planner.run(generate)
    error = caught.value
    assert error.code == code
    assert "internal-marker" not in repr(vars(error))
    assert planner.sends == int(admit)
    if code == "UNKNOWN_OUTCOME":
        assert error.status_code == 409 and not error.headers


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("0", "CNY", "0"),
        ("0.00012", "USD", "0.00012"),
        ("Infinity", "CNY", None),
        ("0.123", "中文元", None),
    ],
)
async def test_minimal_meter_preserves_known_usage_on_invalid_label(
    planner, amount, currency, expected
):
    async def generate(*args, before_provider_attempt):
        await before_provider_attempt()
        return ModelResponse(
            "not-a-label",
            "internal-marker",
            "internal-marker",
            usage=ModelUsage(12, 5, 17, cached_tokens=8, reasoning_tokens=4),
            cost_estimate=CostEstimate(Decimal(amount), currency),
            provider_response_id="internal-marker",
        )

    result = await planner.run(generate)
    assert result["status"] == "CLARIFY"
    assert result["meter"] == {
        "input_tokens": 12,
        "output_tokens": 5,
        "amount": expected,
        "currency": currency if expected is not None else None,
    }
    assert "internal-marker" not in repr(result) and "not-a-label" not in repr(result)


async def test_revocation_after_discovery_suppresses_paid_result(planner, monkeypatch):
    async def generate(*args, before_provider_attempt):
        await before_provider_attempt()
        planner.sends += 1
        return ModelResponse("RESEARCH_QA", "fake", "fake", usage=ModelUsage(10, 1, 11))

    async def discover(*args):
        planner.revoked = True
        return {"datasets": [{"name": "private-material"}]}

    monkeypatch.setattr(service, "match_development", discover)
    with pytest.raises(AgentHubError) as caught:
        await planner.run(generate)
    assert caught.value.status_code == 403 and planner.sends == 1
    assert "private-material" not in repr(vars(caught.value))


async def test_malformed_optional_fields_keep_valid_counts_and_hide_content(planner):
    async def generate(*args, before_provider_attempt):
        await before_provider_attempt()
        return ModelResponse(
            {"internal-marker": "VOICE"},
            "fake",
            "fake",
            usage=ModelUsage(4, 1, 5),
            cost_estimate=SimpleNamespace(amount=Decimal("1"), currency="internal-marker"),
        )

    result = await planner.run(generate)
    assert result["status"] == "CLARIFY"
    assert result["meter"] == dict(input_tokens=4, output_tokens=1, amount=None, currency=None)
    assert "internal-marker" not in repr(result)


async def test_cancelled_request_is_not_swallowed_or_retried(planner):
    async def generate(*args, before_provider_attempt):
        await before_provider_attempt()
        planner.sends += 1
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await planner.run(generate)
    assert planner.sends == 1


async def test_concurrent_callers_keep_separate_receipts(planner):
    both = asyncio.Barrier(2)

    def generator(label, count):
        async def generate(*args, before_provider_attempt):
            await before_provider_attempt()
            await asyncio.wait_for(both.wait(), timeout=2)
            return ModelResponse(label, "fake", "fake", usage=ModelUsage(count, 1, count + 1))

        return generate

    first, second = await asyncio.gather(
        planner.run(generator("VOICE", 11)),
        planner.run(generator("invalid", 27)),
    )
    assert (first["task"], first["meter"]["input_tokens"]) == ("VOICE", 11)
    assert (second["task"], second["meter"]["input_tokens"]) == ("CLARIFY", 27)
