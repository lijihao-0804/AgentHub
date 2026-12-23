"""Check both projections and the installed LiteLLM serializer without sockets."""

import json
from decimal import Decimal

import httpx
import pytest

from packages.model_gateway import provider_policy, timing
from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _request_payload
from packages.model_gateway.adapters.openai_compatible.request import (
    build_request,
)
from packages.model_gateway.contracts import ModelCapabilities, ModelMessage, ModelRequest
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.provider_policy import sampling_options
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _profile,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)

REQUEST = ModelRequest(messages=(ModelMessage("user", "synthetic"),))
OPTIONS = {"enable_thinking", "thinking", "reasoning_effort"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "caps", [{}, {"stream_usage": False}, ModelCapabilities(stream_usage=False)]
)
def test_both_use_policy_once_and_keep_default_usage(monkeypatch, stream, caps):
    route = _profile("deepseek", base_url="https://api.deepseek.com", model="deepseek-flash")
    route[0].capabilities = caps
    calls = []
    options = {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}

    def resolve(*args, stream):
        calls.append((*args, stream))
        return options

    monkeypatch.setattr(provider_policy, "resolve_options", resolve)
    native = build_request(*route, REQUEST, stream=stream)
    legacy = _request_payload(*route, REQUEST, stream=stream)
    assert calls == [(*route, REQUEST, stream)] * 2
    assert native["thinking"] == legacy["thinking"] == {"type": "enabled"}
    assert native["reasoning_effort"] == legacy["extra_body"]["reasoning_effort"] == "high"
    for body in (native, legacy):
        assert ("stream_options" in body) == (stream and caps == {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,base,model,mode,options",
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-flash",
            "high",
            {"reasoning_effort": "high"},
        ),
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-flash",
            "off",
            {"thinking": {"type": "disabled"}},
        ),
        (
            "openai-compatible",
            "https://test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "deepseek-v4.1-flash-1214",
            "off",
            {"enable_thinking": False},
        ),
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-flash",
            None,
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        ),
        (
            "openai-compatible",
            "https://provider.invalid/v1",
            "demo",
            None,
            {"enable_thinking": True, "reasoning_effort": "high"},
        ),
        ("openai", None, "gpt-5.1", "off", {"reasoning_effort": "none"}),
        ("openai", None, "gpt-5-mini", "low", {"reasoning_effort": "low"}),
        ("openai", None, "o3-mini", "high", {"reasoning_effort": "high"}),
    ],
)
async def test_sdk_wire_options_and_private_delta(
    monkeypatch, provider, base, model, mode, options
):
    if mode is None:
        # Exercise hypothetical combinations separately from the real route allowlist.
        monkeypatch.setattr(provider_policy, "resolve_options", lambda *a, **kw: options)
    marks = []
    monkeypatch.setattr(timing, "mark", marks.append)
    bodies = []

    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            raw = _stream_body(model)
            first = raw.split(b"\n", 1)[0]
            for value in ("", "hidden-g2", "hidden-g2"):
                chunk = json.loads(first[6:])
                chunk["choices"][0]["delta"] = {"reasoning_content": value}
                yield b"data: " + json.dumps(chunk).encode() + b"\n\n"
            yield raw

    def respond(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Wire())

    transport = httpx.MockTransport(respond)
    transport.blocked_failure_code = None
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(), egress_transport_factory=lambda *_: transport
    )
    profile, credential = _profile(provider, base_url=base, model=model)
    if provider == "openai" and mode != "off":
        profile.temperature = Decimal("1")
    profile.capabilities = ModelCapabilities(
        stream_usage=False, reasoning_mode=mode, reasoning_modes=(mode,) if mode else ()
    )
    native = build_request(profile, credential, REQUEST, stream=True)
    assert {k: native[k] for k in native.keys() & OPTIONS} == options
    events = [item async for item in adapter.stream(profile, credential, REQUEST)]
    (body,) = bodies
    assert not body.get("stream_options", {}).get("include_usage")
    if provider != "openai":
        assert "stream_options" not in body
    else:
        for payload in (native, body):
            assert payload["max_completion_tokens"] == profile.max_tokens
            assert "max_tokens" not in payload
            if mode != "off":
                assert "temperature" not in payload
            else:
                assert payload["temperature"] == 0
    assert "extra_body" not in body
    assert {k: body[k] for k in body.keys() & OPTIONS} == options
    assert marks == ["first_reasoning_ms", "first_content_ms"]
    assert "hidden-g2" not in repr(events)
    assert events[-1].response.content == "streamed"


@pytest.mark.parametrize("build", [build_request, _request_payload])
@pytest.mark.parametrize("mode", [None, "auto", "default", "low", "high"])
@pytest.mark.parametrize("stream", [False, True])
def test_openai_default_temperature_only(build, mode, stream):
    profile, credential = _profile(
        "openai", base_url="https://api.openai.com/v1/", model="openai/o4-mini"
    )
    profile.capabilities = (
        {} if mode is None else {"reasoning_mode": mode, "reasoning_modes": ["low", "high"]}
    )
    profile.temperature = Decimal("1.000")
    body = build(profile, credential, REQUEST, stream=stream)
    assert body["max_completion_tokens"] == profile.max_tokens
    assert "temperature" not in body and "max_tokens" not in body
    assert body.get("reasoning_effort") == (mode if mode in {"low", "high"} else None)
    for temp in (Decimal("0.7"), Decimal("1.00000000000000001")):
        profile.temperature = temp
        with pytest.raises(ModelGatewayError) as exc:
            build(profile, credential, REQUEST, stream=stream)
        assert exc.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


@pytest.mark.parametrize("build", [build_request, _request_payload])
@pytest.mark.parametrize(
    "provider,base,model",
    [
        ("openai-compatible", "https://api.openai.com/v1", "o3"),
        ("openai-compatible", "https://proxy.invalid/v1", "openai/gpt-5"),
        ("openai", "https://api.openai.com.invalid/v1", "o3-mini"),
        ("openai", "https://api.openai.com/v1/other", "gpt-5"),
        ("openai", "https://api.openai.com/v1", "gpt-5-custom"),
        ("openai", None, "gpt-4o"),
    ],
)
def test_unlisted_routes_keep_sampling_and_legacy_limit(build, provider, base, model):
    profile, credential = _profile(provider, base_url=base, model=model)
    body = build(profile, credential, REQUEST, stream=True)
    assert body["temperature"] == 0 and body["max_tokens"] == profile.max_tokens
    assert "max_completion_tokens" not in body


def test_preflight_requires_explicit_supported_off():
    profile, credential = _profile("openai", base_url="https://api.openai.com/v1", model="gpt-5.2")
    with pytest.raises(ModelGatewayError):
        sampling_options(profile, credential, {})
    options = {"reasoning_effort": "none"}
    assert sampling_options(profile, credential, options) == {
        "max_completion_tokens": profile.max_tokens,
        "temperature": 0,
    }
    profile.model = "o3"
    with pytest.raises(ModelGatewayError):
        sampling_options(profile, credential, options)
