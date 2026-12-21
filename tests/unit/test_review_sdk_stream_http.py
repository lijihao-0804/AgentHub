"""Run installed SDKs over an isolated byte stream, including synthetic SDK stops."""

import gzip

import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelStreamEventType
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _http_response,
    _profile,
    _RecordingFactory,
    _RecordingStream,
    _Resolver,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model"),
    [("openai-compatible", "compatible-synthetic"), ("deepseek", "deepseek-chat")],
)
@pytest.mark.parametrize(
    "end", ["eof", "quoted_marker", "quoted_then_done", "done", "finish", "gzip"]
)
async def test_completion_requires_a_real_terminal_event(monkeypatch, provider, model, end):
    first, last, marker, _ = _stream_body(model).split(b"\n\n")
    partial = first + b"\n\n"
    if end in ("quoted_marker", "quoted_then_done"):
        partial = partial.replace(b"streamed", b"streamed data: [DONE]")
    suffix = {
        "finish": last + b"\n\n",
        "quoted_then_done": marker + b"\n\n",
        "done": marker + b"\n\n",
        "gzip": marker + b"\n\n",
    }.get(end, b"")
    body = (partial + suffix).replace(b"\n", b"\r\n")
    headers = []
    if end == "gzip":
        body = gzip.compress(body)
        headers.append(("Content-Encoding", "gzip"))

    # Delimiters and the sentinel can cross TCP read boundaries.
    original_read = _RecordingStream.read

    async def fragmented(self, *args, **kwargs):
        tail = getattr(self, "_test_pending", None) or await original_read(self, *args, **kwargs)
        self._test_pending = tail[7:]
        return tail[:7]

    monkeypatch.setattr(_RecordingStream, "read", fragmented)
    factory = _RecordingFactory(
        _http_response(body, content_type="text/event-stream", extra_headers=headers)
    )
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(resolver=_Resolver(("8.8.8.8",))),
        egress_transport_factory=factory,
    )
    profile, credential = _profile(provider, base_url="https://compatible.example/v1", model=model)
    request = ModelRequest(messages=(ModelMessage(role="user", content="synthetic"),))
    events = []

    async def stream():
        async for event in adapter.stream(profile, credential, request):
            events.append(event)

    if end in ("eof", "quoted_marker"):
        with pytest.raises(ModelGatewayError) as error:
            await stream()
        assert error.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
        assert all(e.event_type != ModelStreamEventType.COMPLETED for e in events)
    else:
        await stream()
        assert events[-1].event_type == ModelStreamEventType.COMPLETED
        expected = "streamed data: [DONE]" if end == "quoted_then_done" else "streamed"
        assert events[-1].response.content == expected
    assert any(e.event_type == ModelStreamEventType.MESSAGE_DELTA for e in events)
    assert len(factory.built) == 1 and len(factory.built[0].backend.streams) == 1
