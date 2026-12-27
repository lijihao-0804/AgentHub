"""Offline Beijing foreground wire, receipt and spend checks."""

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from packages.voice import profile
from packages.voice.contracts import EXPERT, FOREGROUND, TurnStats, Usage, VoiceError
from packages.voice.provider import AliyunVoiceProvider

HOST = "ws-lab.cn-beijing.maas.aliyuncs.com"


def events():
    return [
        {"model": FOREGROUND, "choices": [{"delta": {"content": "请继续"}}]},
        {"model": FOREGROUND, "choices": [{"delta": {}, "finish_reason": "stop"}]},
        {
            "model": FOREGROUND,
            "choices": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5},
        },
    ]


@pytest_asyncio.fixture
async def wire(monkeypatch):
    rows, calls = events(), []

    def reply(request):
        calls.append(request)
        data = "".join(f"data: {json.dumps(row)}\n\n" for row in rows)
        return httpx.Response(200, content=data + "data: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
        provider = AliyunVoiceProvider(HOST, "offline-placeholder")
        yield provider, rows, calls


async def run(provider, usage, tokens=80, messages=None):
    stream = provider.generate(messages or [], purpose="foreground", max_tokens=tokens, usage=usage)
    return [s async for s in stream]


@pytest.mark.asyncio
async def test_foreground_wire_and_mixed_receipt(wire):
    provider, _, calls = wire
    stats = TurnStats()
    assert stats.foreground_called is stats.foreground_used is False
    usage = Usage(asr_seconds=1, tts_characters=10, expert_in=10, expert_out=2)
    messages = [{"role": "user", "content": "继续"}]
    assert await run(provider, usage, messages=messages) == ["请继续"]
    (request,) = calls
    assert str(request.url) == f"https://{HOST}/compatible-mode/v1/chat/completions"
    assert "cookie" not in request.headers
    payload = json.loads(request.content)
    assert payload["model"] == FOREGROUND == "qwen-flash"
    assert payload["messages"] == messages
    assert payload["enable_thinking"] is False and payload["max_tokens"] == 80
    assert payload["stream"] and payload["stream_options"] == {"include_usage": True}
    assert (usage.foreground_in, usage.foreground_out) == (100, 5)
    assert (usage.classifier_in, usage.classifier_out, usage.reasoning_tokens) == (0, 0, 0)
    assert profile.estimate(usage, classifier=False, expert=True, foreground=True) == Decimal(
        "0.0013885"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("model", [EXPERT, "qwen-flash-2025-07-28", "qwen-flash-latest", None])
async def test_exact_model_every_frame(wire, index, model, caplog):
    provider, rows, calls = wire
    rows[index].update(model=model, message="private-marker")
    usage = Usage()
    with pytest.raises(VoiceError, match="^voice_model$") as exc:
        await run(provider, usage)
    assert not usage.complete and len(calls) == 1
    assert "private-marker" not in str(exc.value) + caplog.text
    assert "offline-placeholder" not in str(exc.value) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [True, 79, 81, 2048])
async def test_no_escalation(wire, tokens):
    provider, _, calls = wire
    with pytest.raises(VoiceError):
        await run(provider, Usage(), tokens)
    with pytest.raises(VoiceError):
        await run(provider, Usage(), messages=[{"role": "tool", "content": "test"}])
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["reasoning_content", "function_call", "tool_calls"])
async def test_reject_non_text_generation(wire, key):
    provider, rows, _ = wire
    rows[0]["choices"][0]["delta"][key] = "private-marker"
    with pytest.raises(VoiceError, match="^voice_content$"):
        await run(provider, Usage())


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, 0, -1, 81])
async def test_absent_or_invalid_receipt(wire, count):
    provider, rows, _ = wire
    if count is None:
        rows.pop()
    else:
        rows[-1]["usage"]["completion_tokens"] = count
    usage = Usage(asr_seconds=1, tts_characters=1)
    await run(provider, usage)
    assert not usage.complete
    assert profile.estimate(usage, classifier=False, expert=False, foreground=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_no_reasoning_or_duplicate_charge(wire, duplicate):
    provider, rows, _ = wire
    if duplicate:
        rows.append(rows[-1])
    else:
        rows[-1]["usage"]["completion_tokens_details"] = {"reasoning_tokens": 1}
    usage = Usage()
    with pytest.raises(VoiceError):
        await run(provider, usage)
    assert not usage.complete and usage.foreground_out <= 5
    assert usage.reasoning_tokens == usage.expert_out == 0


def test_reservation_and_legacy_estimate():
    usage = Usage(asr_seconds=1, tts_characters=1)
    assert profile.RESERVATION == Decimal("0.60")
    assert profile.estimate(usage, classifier=False, expert=False) == Decimal("0.00043")
    assert profile.estimate(usage, classifier=False, expert=False, foreground=True) is None
    usage.foreground_in = 128_001
    usage.foreground_out = 1
    assert profile.estimate(usage, classifier=False, expert=False, foreground=True) is None
    usage.foreground_in = 1
    usage.tts_characters = 6000
    assert profile.estimate(usage, classifier=False, expert=False, foreground=True) == Decimal(
        "0.60033165"
    )


def test_profile_freezes_semantic_version_and_price_without_disk(monkeypatch):
    monkeypatch.setattr(Path, "read_bytes", lambda path: pytest.fail("runtime source read"))
    digest = profile.voice_profile_hash
    original = digest()
    with monkeypatch.context() as patch:
        patch.setattr(profile, "POLICY_VERSION", "different")
        assert digest() != original
    assert digest() == original
    monkeypatch.setitem(profile.PRICES, "foreground_input_million", "0.16")
    assert digest() != original
