"""Offline group 6 regressions for the 2026-12-27 model gateway review."""

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpcore
import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import inspect

from packages.core.redis_guard import REDIS_PRIMARY_GUARD
from packages.model_gateway.adapters.common import transport
from packages.model_gateway.adapters.litellm import provider_http
from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _StreamEnd
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.adapters.openai_compatible.usage import normalize_usage
from packages.model_gateway.circuit_breaker import ModelCircuitBreaker
from packages.model_gateway.contracts import ModelUsage
from packages.model_gateway.credentials import CredentialEncryptionError, ProviderCredentialCipher
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import _receipt_trace_attributes
from packages.model_gateway.model_admission import _MODEL_TAKE, _UNDO
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.model_gateway.timing import mark_dispatch
from tests.unit.test_model_gateway_run_budget import RecordingAttemptBudget
from tests.unit.test_model_gateway_service import request, response
from tests.unit.test_plat04_quota import configured


async def _invoke(gateway, ctx, pid, streaming, attempts=2):
    args = (ctx, pid, request(retry_attempts=attempts))
    if not streaming:
        return await gateway.generate(*args)
    events = [event async for event in gateway.stream(*args)]
    return events[-1].response


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("source", ["budget", "final", "cancel"])
async def test_refuse_before_adapter_returns_original_debit(monkeypatch, streaming, source):
    gateway, ctx, pid, redis, _ = configured()
    principal = ctx.organization.principal.model_copy(update={"user_id": str(uuid4())})
    org = ctx.organization.model_copy(update={"principal": principal})
    ctx = ctx.model_copy(update={"organization": org})
    admission = gateway.workspace_quota.admission
    admission.guarded = True
    admission.limits = replace(admission.limits, user_rpm=10, user_daily_micros=50)
    redis.eval.side_effect = [[0, 1700000000], 1]
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    denial = ModelAttemptBudgetError("CASE_BUDGET_EXCEEDED", "denied")
    if source == "budget":
        budget.failure_code = denial.code
    else:
        monkeypatch.setattr(
            "packages.model_gateway.gateway.check_dispatch",
            AsyncMock(
                side_effect=[None, asyncio.CancelledError() if source == "cancel" else denial]
            ),
        )
    error = asyncio.CancelledError if source == "cancel" else ModelAttemptBudgetError
    with pytest.raises(error) as caught:
        await _invoke(gateway, ctx, pid, streaming)
    if source != "cancel":
        assert caught.value.code == denial.code
    take, undo = [call.args for call in redis.eval.await_args_list]
    assert take[0] == REDIS_PRIMARY_GUARD + _MODEL_TAKE
    assert undo[0] == REDIS_PRIMARY_GUARD + _UNDO
    assert take[1] == 7 and undo[1:10] == take[1:10]  # same keys and lease ID
    assert undo[10:] == (1700000000, 250, 2, 1700000000 // 86400, "202311", 1, 1)
    assert not gateway.adapter.complete_calls and not gateway.adapter.stream_calls
    assert not admission._active and admission.redis is redis


@pytest.mark.asyncio
async def test_durable_before_attempt_refusal_does_not_keep_redis_charge():
    gateway, ctx, pid, redis, _ = configured()
    redis.eval.side_effect = [[0, 1700000000], 1]
    chain = await gateway.resolver.resolve_chain(ctx, pid)
    before = AsyncMock(side_effect=ModelAttemptBudgetError("CASE_LIMIT", "denied"))
    with pytest.raises(ModelAttemptBudgetError) as error:
        await gateway._generate_chain(ctx, pid, chain, request(), before_provider_attempt=before)
    assert error.value.code == "CASE_LIMIT" and not gateway.adapter.complete_calls
    before.assert_awaited_once()
    assert [c.args[0] for c in redis.eval.await_args_list] == [_MODEL_TAKE, _UNDO]


@pytest.mark.asyncio
async def test_month_rollover_only_retries_explicit_no_write():
    gateway, ctx, pid, redis, _ = configured()
    stamp = 1704067200
    redis.time.side_effect = [(stamp - 1, 0), (stamp, 0)]
    redis.eval.side_effect = [-2, [0, stamp]]
    gateway.adapter.complete_outcomes["primary"] = [response("ok")]
    await _invoke(gateway, ctx, pid, False)
    old, new = [c.args for c in redis.eval.await_args_list]
    assert old[4].endswith(":202312") and new[4].endswith(":202401")
    assert new[14] == old[14] + 1 == stamp // 86400
    assert gateway.adapter.complete_calls == ["primary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [-1, -2, TimeoutError(), [0, False]])
async def test_redis_uncertainty_never_dispatches_or_refunds(reply):
    gateway, ctx, pid, redis, _ = configured()
    redis.eval.side_effect = [reply, reply]
    with pytest.raises(ModelAttemptBudgetError) as error:
        await _invoke(gateway, ctx, pid, False)
    assert error.value.code == "WORKSPACE_QUOTA_UNAVAILABLE"
    assert redis.eval.await_count == (2 if reply == -2 else 1)
    assert not gateway.adapter.complete_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_active_lease_loss_is_unknown_not_caller_cancel(streaming):
    gateway, ctx, pid, redis, _ = configured()
    gateway.workspace_quota.admission.lease_ms = 300
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    redis.eval.side_effect = [[0, 1700000000], 0]
    gateway.adapter.stream_outcomes["primary"] = "pre-visible-timeout"
    gateway.adapter.stream_delays["primary"] = gateway.adapter.complete_delays["primary"] = 5
    with pytest.raises(ModelAttemptBudgetError) as error:
        await asyncio.wait_for(_invoke(gateway, ctx, pid, streaming), timeout=3)
    assert error.value.code == "UNKNOWN_OUTCOME"
    assert budget.unknown == budget.reservations and len(budget.unknown) == 1
    assert redis.eval.await_count == 2 and redis.eval.await_args.args[1] == 1
    assert gateway.adapter.complete_calls + gateway.adapter.stream_calls == ["primary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("quota", [False, True])
async def test_opaque_after_send_never_changes_route(streaming, quota):
    gateway, ctx, pid, redis, _ = configured()
    redis.eval.return_value = [0, 1700000000]
    if not quota:
        gateway.workspace_quota = None
    calls = []

    async def fail(profile, *_):
        mark_dispatch()
        calls.append(profile.model)
        raise RuntimeError("local decoder")

    async def fail_stream(*args):
        yield await fail(*args)

    gateway.adapter.complete = fail
    gateway.adapter.stream = fail_stream
    with pytest.raises(ModelAttemptBudgetError) as error:
        await _invoke(gateway, ctx, pid, streaming)
    assert error.value.code == "UNKNOWN_OUTCOME"
    assert calls == ["primary"] and redis.eval.await_count == int(quota)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("status", [400, 408, 500, 503])
@pytest.mark.parametrize("legacy", [False, True])
async def test_confirmed_provider_status_survives_wire_and_quota(streaming, status, legacy):
    gateway, ctx, pid, redis, _ = configured()
    redis.eval.return_value = [0, 1700000000]
    calls = []
    credential = next(iter(gateway.repository.credentials.values()))
    credential.provider = "openai-compatible"
    credential.base_url = "https://offline.invalid/v1"

    async def wire(req):
        mark_dispatch()
        calls.append(json.loads(req.content)["model"])
        if len(calls) == 1:
            return httpx.Response(status, json={"error": {"message": "unavailable"}})
        choice = {"delta" if streaming else "message": {"content": "ok"}, "finish_reason": "stop"}
        data = {"choices": [choice]}
        if streaming:

            async def body():
                yield ("data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n").encode()

            return httpx.Response(200, content=body())
        return httpx.Response(200, json=data)

    class SDK:
        async def acompletion(self, **kwargs):
            client = kwargs["client"]
            try:
                reply = await client._client.post(
                    "https://offline.invalid/v1/chat/completions", json={"model": kwargs["model"]}
                )
            except ModelGatewayError:
                raise RuntimeError("SDK wrapper") from None
            return [json.loads(reply.text.splitlines()[0][6:])] if streaming else reply.json()

    options = dict(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(wire),
    )
    gateway.adapter = (
        LiteLLMProviderAdapter(client=SDK(), **options)
        if legacy
        else NativeProviderAdapter(**options)
    )
    result = await _invoke(gateway, ctx, pid, streaming)
    expected = "fallback" if status == 400 else "primary"
    assert result.model == expected and result.content == "ok"
    assert [m.split("/")[-1] for m in calls] == ["primary", expected]
    assert redis.eval.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [TimeoutError, asyncio.CancelledError])
async def test_pool_timeout_exit_always_releases_slot(monkeypatch, exc):
    registry = transport._Registry()

    @asynccontextmanager
    async def on_exit(*_):
        yield
        raise exc()

    monkeypatch.setattr(transport.asyncio, "timeout", on_exit)
    expected = httpcore.PoolTimeout if exc is TimeoutError else exc
    with pytest.raises(expected):
        async with registry.lease(("unit",), None, None, None, {}, None):
            pytest.fail("pool checkout failed")
    assert not registry.slots and registry.available.is_set()
    await registry.aclose()


@pytest.mark.asyncio
async def test_litellm_limits_decoded_bytes_and_preserves_readable_receipt():
    seen = []

    async def chunks():
        for block in (b"123", b"4", b"5"):
            seen.append(block)
            yield block

    async with aclosing(httpx.Response(200, content=chunks())) as reply:
        with pytest.raises(ModelGatewayError) as failure:
            await provider_http._buffer_bounded(reply, 3)
        assert failure.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
        assert seen == [b"123", b"4"]
    response_ok = httpx.Response(200, content=chunks())
    await provider_http._buffer_bounded(response_ok, 5)
    assert response_ok.content == b"12345"


@pytest.mark.parametrize("bad", [True, -1, 4, "1"])
def test_reasoning_is_an_optional_strict_subset(bad):
    usage = {"prompt_tokens": 2, "completion_tokens": 3, "reasoning_tokens": bad}
    assert normalize_usage(usage) == ModelUsage(2, 3, 5)
    with pytest.raises(ValueError):
        ModelUsage(2, 3, 5, reasoning_tokens=bad)


def test_usage_only_wire_trailer_with_reasoning_is_metered_once():
    end = _StreamEnd()
    end.http = True
    raw = {
        "prompt_tokens": 4,
        "completion_tokens": 3,
        "completion_tokens_details": {"reasoning_tokens": 2},
    }
    end.feed(b'data: {"choices":[{"delta":{"content":"text"}}]}\n\n')
    end.feed(b"data: " + json.dumps({"usage": raw}).encode() + b"\n\n")
    assert end.confirmed(None, ["text"], {})
    assert end.reported_usage == ModelUsage(4, 3, 7, reasoning_tokens=2)
    fields = _receipt_trace_attributes(replace(response("ok"), usage=end.reported_usage))
    assert fields["reasoning_tokens"] == 2 and fields["total_tokens"] == 7
    assert normalize_usage(dict(raw, reasoning_tokens=1)).reasoning_tokens is None


def test_cipher_active_previous_and_retirement():
    old, active = Fernet.generate_key(), Fernet.generate_key()
    old_token = ProviderCredentialCipher(old).encrypt("synthetic")
    settings = SimpleNamespace(
        environment="production",
        credential_master_key=SecretStr(active.decode()),
        credential_previous_master_keys=(SecretStr(old.decode()),),
    )
    ring = ProviderCredentialCipher.from_settings(settings)
    assert ring.decrypt(old_token) == "synthetic"
    current = ProviderCredentialCipher(active)
    assert current.decrypt(ring.rotate(old_token)) == "synthetic"
    assert current.decrypt(ring.encrypt("new")) == "new"
    with pytest.raises(CredentialEncryptionError):
        current.decrypt(old_token)
    for unsafe in ("", "short", "x" * 44, " " + active.decode()):
        settings.credential_master_key = unsafe
        with pytest.raises(CredentialEncryptionError):
            ProviderCredentialCipher.from_settings(settings)


def test_local_compatibility_keys_use_independent_salts():
    settings = SimpleNamespace(environment="test", credential_master_key="short")
    with pytest.raises(CredentialEncryptionError):
        ProviderCredentialCipher.from_settings(settings)
    settings.credential_master_key = "unit-fixture-only"
    cipher = ProviderCredentialCipher.from_settings(settings)
    one, two = cipher.encrypt("fixture"), cipher.encrypt("fixture")
    assert one.split(":")[2] != two.split(":")[2]
    assert ProviderCredentialCipher.from_settings(settings).decrypt(one) == "fixture"


@pytest.mark.asyncio
async def test_orm_identity_map_never_gets_decrypted_field():
    gateway, ctx, _, _, _ = configured()
    row = next(iter(gateway.repository.credentials.values()))
    cipher = ProviderCredentialCipher(Fernet.generate_key())
    row.secret = None
    row.secret_ciphertext = cipher.encrypt("synthetic")
    result = Mock()
    result.scalar_one_or_none.return_value = row
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    repository = SqlAlchemyModelGatewayRepository(session, credential_cipher=cipher)
    copy = await repository.get_provider_credential(ctx, row.id)
    assert copy is not row and inspect(copy).transient
    assert copy.secret == "synthetic" and copy.secret_ciphertext is None
    assert row.secret is None and row.secret_ciphertext is not None


def test_boolean_probe_expires_but_cannot_steal_ticketed_probe():
    now = [0]
    breaker = ModelCircuitBreaker(
        failure_threshold=1, recovery_timeout_seconds=2, clock=lambda: now[0]
    )
    breaker.record_failure("provider", "model")
    now[0] = 2
    assert breaker.allow("provider", "model")
    assert not breaker.allow("provider", "model")
    now[0] = 4
    probe = breaker.acquire("provider", "model")
    assert probe is not None
    now[0] = 8
    breaker.record_success("provider", "model")
    assert not breaker.allow("provider", "model")
    breaker.record_success(*probe)
    assert breaker.allow("provider", "model")


@pytest.mark.asyncio
async def test_lost_compensation_receipt_does_not_loop_or_hide_rejection(caplog):
    gateway, ctx, pid, redis, _ = configured()
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    budget.failure_code = "RUN_BUDGET_EXCEEDED"
    redis.eval.side_effect = [[0, 1700000000], TimeoutError("private")]
    with pytest.raises(ModelAttemptBudgetError) as error:
        await _invoke(gateway, ctx, pid, False)
    assert error.value.code == budget.failure_code
    assert not gateway.adapter.complete_calls and redis.eval.await_count == 2
    assert "compensation_unconfirmed" in caplog.text and "private" not in caplog.text


@pytest.mark.asyncio
async def test_confirmed_generic_http_400_without_fallback_closes_normally():
    gateway, ctx, pid, redis, _ = configured()
    gateway.repository.profiles[pid].fallback_profile_id = None
    redis.eval.return_value = [0, 1700000000]

    async def wire(_):
        mark_dispatch()
        return httpx.Response(400, json={"error": {"message": "invalid"}})

    gateway.adapter = NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(wire),
    )
    with pytest.raises(ModelGatewayError) as error:
        await _invoke(gateway, ctx, pid, False)
    assert error.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert not error.value.retryable and redis.eval.await_count == 1


def test_native_default_with_explicit_litellm_override_imports_offline():
    import os
    import subprocess
    import sys

    code = """
import os
import sys
from types import SimpleNamespace
sys.path.insert(0, os.getcwd())
from packages.model_gateway.registry import ProviderRegistry
assert "litellm" not in sys.modules
seen = []
def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        seen.append(event)
        raise RuntimeError("unexpected I/O")
sys.addaudithook(offline)
registry = ProviderRegistry()
assert registry.default == "native"
profile = SimpleNamespace(capabilities=SimpleNamespace(gateway_adapter="litellm"))
registry.resolve(profile)
from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info
assert not seen and get_model_cost_map_source_info()["source"] == "local"
assert os.getenv("LITELLM_LOCAL_MODEL_COST_MAP") == "false"
"""
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "TMP", "TEMP") if name in os.environ}
    env.update(LITELLM_LOCAL_MODEL_COST_MAP="false", AGENTHUB_MODEL_ADAPTER="native")
    subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", code],
        env=env,
        check=True,
        timeout=45,
    )
