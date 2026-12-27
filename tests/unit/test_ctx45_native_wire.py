"""Offline HTTP contract for ContextTransport with and without strict decoding."""

import json
from unittest.mock import Mock

import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.egress import ProviderEgressPolicy
from scripts.ctx43_gateway import ContextTransport, MeteringFailure
from scripts.ctx45_format import decision_schema, schema_bytes

BASE = "https://synthetic-wire.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
MESSAGES = [{"role": "user", "content": "Return JSON for 合成输入"}]
LIMIT = 256


def wire_ledger():
    ledger = Mock(spec_set=["reserve", "dispatch", "settle"])
    ledger.reserve.return_value = True
    ledger.dispatch.side_effect = lambda request_id, *, authorize: authorize()
    ledger.settle.return_value = True
    return ledger


def transport(ledger, handler):
    # Supply synthetic fields directly, without the inherited configuration loader.
    client = ContextTransport.__new__(ContextTransport)
    client._workspace = "00000000-0000-4000-8000-000000000001"
    client._base = BASE
    client._key = "synthetic-wire-token"
    client._ledger = ledger
    client._adapter = NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(handler),
    )
    return client


def stream(output=12):
    events = [
        {"choices": [{"index": 0, "delta": {"content": '{"action":'}}]},
        {"choices": [{"index": 0, "delta": {"content": '"unknown"}'}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 33,
                "completion_tokens": output,
                "total_tokens": 33 + output,
            },
        },
    ]
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, text=data + "data: [DONE]\n\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [None, False, True])
async def test_native_wire(strict):
    ledger = wire_ledger()
    grant = Mock(return_value=True)
    sent = []

    def capture(request):
        sent.append(request)
        return stream()

    client = transport(ledger, capture)
    options = {} if strict is None else {"strict_decision": strict}
    text, _ = await client.request(
        "wire", MESSAGES, window=1536, reserve=LIMIT, authorize=grant, **options
    )
    assert text == '{"action":"unknown"}'
    (request,) = sent
    assert request.method == "POST"
    assert str(request.url) == BASE + "/chat/completions"
    assert request.headers["authorization"] == "Bearer synthetic-wire-token"
    body = json.loads(request.content)
    expected = {
        "model": "deepseek-v4.1-flash-1214",
        "messages": MESSAGES,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": LIMIT,
    }
    size = len(json.dumps(MESSAGES, ensure_ascii=False, separators=(",", ":")).encode())
    if strict:
        schema = decision_schema()
        expected["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.name,
                "schema": dict(schema.json_schema),
                "strict": True,
            },
        }
        size += schema_bytes(schema)
        assert body["response_format"]["json_schema"]["strict"] is True
    assert body == expected
    assert type(body["temperature"]) in (float, int)
    assert body["enable_thinking"] is False
    ledger.reserve.assert_called_once_with("wire", input_bytes=size, max_tokens=LIMIT)
    ledger.dispatch.assert_called_once()
    assert ledger.dispatch.call_args.args == ("wire",)
    assert grant.call_count == 2
    ledger.settle.assert_called_once_with("wire", input_tokens=33, output_tokens=12)


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("failure", ["denied", "503", "partial", "overrun"])
async def test_failure_never_redispatched(strict, failure):
    ledger = wire_ledger()
    grant = Mock(return_value=True)
    ledger.reserve.return_value = failure != "denied"
    sent = []

    def capture(request):
        sent.append(request)
        if failure == "partial":
            prefix = stream().text.split("\n\n", 1)[0]
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=prefix + "\n\n"
            )
        return stream(LIMIT + 1) if failure == "overrun" else httpx.Response(503)

    client = transport(ledger, capture)
    for attempt in ("first", "blocked"):
        with pytest.raises(MeteringFailure):
            await client.request(
                attempt,
                MESSAGES,
                window=1536,
                reserve=LIMIT,
                strict_decision=strict,
                authorize=grant,
            )
    assert len(sent) == (0 if failure == "denied" else 1)
    ledger.reserve.assert_called_once()
    assert ledger.dispatch.call_count == (0 if failure == "denied" else 1)
    assert grant.call_count == (1 if failure == "denied" else 2)
    ledger.settle.assert_not_called()
