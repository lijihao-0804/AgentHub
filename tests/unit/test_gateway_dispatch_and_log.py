import json
import logging

import pytest

from packages.core.logging.json_logging import JsonFormatter
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.model_gateway.timing import mark_dispatch
from tests.unit.test_model_gateway_service import FakeAdapter, FakeRepository, request, setup_chain


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("sent", [True, False])
async def test_no_fallback_on_lost_response_or_terminal_timeout(stream, sent):
    ctx, profiles, credential = setup_chain()
    calls = []

    class Lost(FakeAdapter):
        async def complete(self, profile, *_):
            calls.append(profile.model)
            if sent:
                mark_dispatch()
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT, retryable=sent)

        async def stream(self, *args):
            yield await self.complete(*args)

    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), Lost())
    args = (ctx, profiles[0].id, request(retry_attempts=3))
    with pytest.raises(ModelAttemptBudgetError if sent else ModelGatewayError) as failure:
        if stream:
            async for _ in gateway.stream(*args):
                pytest.fail("unexpected output")
        else:
            await gateway.generate(*args)
    assert failure.value.code == (
        "UNKNOWN_OUTCOME" if sent else ModelGatewayErrorCode.MODEL_TIMEOUT
    )
    assert calls == ["primary"]


def test_safe_production_log_preserves_only_verified_metadata():
    record = logging.makeLogRecord(
        dict(
            msg="agenthub_trace_span",
            trace_span={
                "span": "model.generate",
                "first_content_ms": 93.125,
                "gateway_adapter": "native",
                "gateway_signature": "f" * 64,
                "model": "secretAlias",
                "reasoning_mode": "low",
                "delta": "secret",
                "reasoning": "secret",
                "operation": "stream",
                "total_ms": float("nan"),
                "response_headers_ms": True,
            },
        )
    )
    encoded = JsonFormatter().format(record)
    assert "secret" not in encoded
    fields = json.loads(encoded)["trace_span"]
    assert fields["first_content_ms"] == 93.125
    assert fields["gateway_signature"] == "f" * 64
    assert fields["operation"] == "stream" and fields["gateway_adapter"] == "native"
    assert "total_ms" not in fields and "response_headers_ms" not in fields
