"""Offline first-delta checks through both real SDK paths, with no wall-clock threshold."""

import zlib

import httpx
import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _profile,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)


class _Wire(httpx.AsyncByteStream):
    def __init__(self, first, tail, compress):
        self.first = first
        self.tail = tail
        self.compress = compress
        self.read_tail = False

    async def __aiter__(self):
        if self.compress:
            # An ordinary gzip encoder can emit only the header until its next flush.
            encoder = zlib.compressobj(wbits=31)
            yield encoder.compress(self.first)
            self.read_tail = True
            yield encoder.compress(self.tail) + encoder.flush()
        else:
            for byte in self.first:
                yield bytes([byte])
            self.read_tail = True
            yield self.tail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model",
    [
        ("openai-compatible", "compatible-synthetic"),
        ("deepseek", "deepseek-chat"),
    ],
)
@pytest.mark.parametrize("case", ["negotiated", "mixed", "cr", "crlf", "forced_gzip"])
async def test_first_delta_before_reading_next_event(provider, model, case):
    first, tail = _stream_body(model).split(b"\n\n", 1)
    first = first.replace(b"streamed", "首".encode())
    first += {"mixed": b"\n\r\n", "cr": b"\r\r", "crlf": b"\r\n\r\n"}.get(case, b"\n\n")
    wires = []

    def respond(request):
        compress = case == "forced_gzip" or (
            case == "negotiated" and "gzip" in request.headers["accept-encoding"]
        )
        wire = _Wire(first, tail, compress)
        wires.append(wire)
        headers = {"content-type": "text/event-stream"}
        if compress:
            headers["content-encoding"] = "gzip"
        return httpx.Response(200, headers=headers, stream=wire)

    transport = httpx.MockTransport(respond)
    transport.blocked_failure_code = None
    adapter = LiteLLMProviderAdapter(egress_transport_factory=lambda *_: transport)
    route = _profile(provider, base_url="https://compatible.example/v1", model=model)
    request = ModelRequest(messages=(ModelMessage("user", "synthetic"),))
    events = adapter.stream(*route, request)
    delta = await anext(events)
    early = not wires[0].read_tail
    remaining = [event async for event in events]
    assert len(wires) == 1
    assert delta.message_delta == remaining[-1].response.content == "首"
    assert remaining[-1].response.usage.total_tokens == 3
    if case != "forced_gzip":
        assert early
