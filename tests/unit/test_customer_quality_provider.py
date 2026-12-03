import asyncio
import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from benchmarks.evaluation.experiments.customer_quality_20261105.budget import (
    DISPATCHED,
    SETTLED,
    UNKNOWN_OUTCOME,
    BudgetHalted,
    CallStateConflict,
    ResearchBudgetLedger,
)
from benchmarks.evaluation.experiments.customer_quality_20261105.provider import (
    MODEL,
    BudgetedAliyunClient,
    BudgetedProviderError,
)
from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelToolDefinition
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from tests.unit.test_provider_http_egress import (
    _completion_body,
    _http_response,
    _RecordingFactory,
    _Resolver,
)

BASE_URL = "https://synthetic-workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
API_KEY = "synthetic-test-key-must-not-be-recorded"
CASE_ID = "52f0cfa1-7794-4af4-88f1-ccad9518f0ae"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 307, 503])
async def test_default_completion_uses_one_guarded_request_per_reservation(
    tmp_path, monkeypatch, status
):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("T04 must use the adapter's guarded transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", unexpected_transport)
    data = _completion_body(MODEL) if status == 200 else b"{}"
    headers = (("Location", "https://unapproved.example/model"),) if status == 307 else ()
    factory = _RecordingFactory(_http_response(data, status=status, extra_headers=headers))
    resolver = _Resolver(("8.8.8.8",))
    ledger = ResearchBudgetLedger(tmp_path / "budget.sqlite3")
    meter = BudgetedAliyunClient(ledger, BASE_URL, tmp_path / "private")
    adapter = LiteLLMProviderAdapter(
        client=meter,
        egress_policy=ProviderEgressPolicy(resolver=resolver),
        egress_transport_factory=factory,
    )
    with meter.scope(f"case/{CASE_ID}/solver", _metadata("runtime")):
        if status == 200:
            response = await adapter.complete(_profile(), _credential(), _request())
            assert response.content == "guarded"
        else:
            with pytest.raises(ModelGatewayError) as raised:
                await adapter.complete(_profile(), _credential(), _request())
            if status == 307:
                assert raised.value.code is ModelGatewayErrorCode.MODEL_TARGET_FORBIDDEN

    (bound,) = factory.built
    assert bound.endpoint.url == BASE_URL
    assert resolver.calls == [(bound.endpoint.host, 443)]
    assert bound.backend.connect_calls == [("8.8.8.8", 443)]
    wire = b"".join(bound.backend.streams[0].writes)
    request_headers, request_body = wire.split(b"\r\n\r\n", 1)
    assert request_headers.startswith(b"POST /compatible-mode/v1/chat/completions HTTP/1.1\r\n")
    assert json.loads(request_body)["model"] == MODEL
    summary = ledger.summary()
    assert summary["dispatch_marks"] == 1
    expected = SETTLED if status == 200 else UNKNOWN_OUTCOME
    assert [record["status"] for record in meter.records] == [expected]
    assert summary["halted"] == (status != 200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sdk_kwargs", "failure_code"),
    [
        ({}, "GATEWAY_CLIENT_REQUIRED"),
        (
            {"client": SimpleNamespace(base_url=BASE_URL, max_retries=1)},
            "INVALID_RETRY_POLICY",
        ),
        (
            {"client": SimpleNamespace(base_url="https://unapproved.example/v1", max_retries=0)},
            "INVALID_PROVIDER_ENDPOINT",
        ),
    ],
)
async def test_invalid_gateway_client_refuses_before_reserving(
    tmp_path, monkeypatch, sdk_kwargs, failure_code
):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("Invalid gateway client must prevent network I/O")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", unexpected_transport)
    ledger = ResearchBudgetLedger(tmp_path / "budget.sqlite3")
    meter = BudgetedAliyunClient(ledger, BASE_URL, tmp_path / "private")
    with meter.scope(f"case/{CASE_ID}/solver", _metadata("runtime")):
        with pytest.raises(BudgetedProviderError, match=failure_code):
            await meter.acompletion(**_payload(), **sdk_kwargs)

    assert ledger.summary()["occupied_cny"] == 0
    assert ledger.summary()["dispatch_marks"] == 0
    assert meter.records == []


class RecordingClient:
    def __init__(self, ledger: ResearchBudgetLedger) -> None:
        self.ledger = ledger
        self.calls: list[dict[str, object]] = []

    async def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        with sqlite3.connect(self.ledger.db_path) as connection:
            status = connection.execute(
                "SELECT status FROM research_budget_calls ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
        assert status == DISPATCHED
        return _provider_response()


class FailingClient:
    def __init__(self, error_name: str) -> None:
        self.error_name = error_name
        self.calls = 0

    async def __call__(self, **_kwargs):
        self.calls += 1
        if self.error_name == "cancelled":
            raise asyncio.CancelledError
        raise RuntimeError(f"provider exception {API_KEY}")


def _provider_response():
    return SimpleNamespace(
        model=MODEL,
        usage=SimpleNamespace(
            prompt_tokens=123,
            completion_tokens=45,
            total_tokens=168,
        ),
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="Synthetic reply",
                    tool_calls=[
                        SimpleNamespace(
                            id="provider-call-id-not-a-logical-key",
                            type="function",
                            function=SimpleNamespace(
                                name="lookup_policy",
                                arguments='{"topic":"refund"}',
                            ),
                        )
                    ],
                ),
                finish_reason="tool_calls",
            )
        ],
    )


def _request() -> ModelRequest:
    return ModelRequest(
        messages=(
            ModelMessage(
                role="system",
                content="Synthetic policy.",
            ),
            ModelMessage(role="user", content="Synthetic customer request."),
        ),
        tools=(
            ModelToolDefinition(
                name="lookup_policy",
                description="Synthetic lookup tool.",
                parameters={
                    "type": "object",
                    "properties": {"topic": {"type": "string"}},
                },
            ),
        ),
    )


def _payload(max_tokens: int = 2_048) -> dict[str, object]:
    return {
        "model": f"openai/{MODEL}",
        "api_base": BASE_URL,
        "api_key": API_KEY,
        "num_retries": 0,
        "stream": False,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "timeout": 30.0,
        "messages": [{"role": "user", "content": "Synthetic customer request."}],
        "tools": [],
    }


def _profile():
    from packages.model_gateway.contracts import ModelCapabilities

    return SimpleNamespace(
        model=MODEL,
        temperature=0,
        max_tokens=2_048,
        timeout_seconds=30,
        capabilities=ModelCapabilities(),
    )


def _credential():
    return SimpleNamespace(
        provider="openai-compatible",
        base_url=BASE_URL,
        secret=API_KEY,
    )


def _all_mapping_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _all_mapping_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_mapping_keys(item)


def _metadata(phase):
    return {
        "phase": phase,
        "case_id": CASE_ID,
        "variant": "candidate",
        "model": MODEL,
        "provider": "aliyun",
    }


@pytest.mark.asyncio
async def test_success_dispatches_only_after_durable_mark_and_settles_usage(tmp_path):
    ledger = ResearchBudgetLedger(tmp_path / "budget.sqlite3")
    fake = RecordingClient(ledger)
    meter = BudgetedAliyunClient(
        ledger=ledger,
        base_url=BASE_URL,
        private_dir=tmp_path / "private",
        client=fake,
    )
    adapter = LiteLLMProviderAdapter(client=meter)
    runtime_key = f"case/{CASE_ID}/runtime"
    judge_key = f"case/{CASE_ID}/judge"

    with meter.scope(runtime_key, _metadata("runtime")):
        runtime_response = await adapter.complete(_profile(), _credential(), _request())
    with meter.scope(judge_key, _metadata("judge")):
        judge_response = await adapter.complete(_profile(), _credential(), _request())

    assert runtime_response.content == judge_response.content == "Synthetic reply"
    assert runtime_response.usage is not None
    assert runtime_response.usage.total_tokens == 168
    assert len(fake.calls) == 2
    assert fake.calls[0]["api_base"] == BASE_URL
    assert fake.calls[0]["model"] == f"openai/{MODEL}"
    assert fake.calls[0]["num_retries"] == 0
    assert fake.calls[0]["stream"] is False
    assert fake.calls[0]["max_tokens"] == 2_048
    assert fake.calls[0]["temperature"] == 0
    assert "extra_body" not in fake.calls[0]

    summary = ledger.summary()
    assert summary["status_counts"][SETTLED] == 2
    assert summary["dispatch_marks"] == 2
    assert summary["actual_settled_cny"] == Decimal("0.001212")
    assert summary["held_reserved_cny"] == 0
    assert summary["halted"] is False
    assert len(meter.records) == 2
    assert [record["metadata"]["phase"] for record in meter.records] == ["runtime", "judge"]
    assert {record["logical_call_key"] for record in meter.records} == {
        f"{runtime_key}/1",
        f"{judge_key}/1",
    }
    attempt = meter.records[1]
    assert attempt["metadata"]["case_id"] == CASE_ID
    assert attempt["usage"] == {
        "prompt_tokens": 123,
        "completion_tokens": 45,
        "total_tokens": 168,
    }
    assert attempt["actual_cny"] == Decimal("0.000606")
    assert attempt["estimated_cny"] == Decimal("5.242880")
    assert attempt["status"] == SETTLED
    assert attempt["latency_ms"] >= 0
    assert "content" not in attempt
    assert "messages" not in attempt
    assert API_KEY not in repr(attempt)
    assert BASE_URL not in repr(attempt)
    with sqlite3.connect(ledger.db_path) as connection:
        logical_keys = {
            row[0]
            for row in connection.execute("SELECT logical_call_key FROM research_budget_calls")
        }
    assert logical_keys == {f"{runtime_key}/1", f"{judge_key}/1"}

    evidence_files = list((tmp_path / "private").glob("*.json"))
    assert len(evidence_files) == 2
    serialized_records = [
        evidence_file.read_text(encoding="utf-8") for evidence_file in evidence_files
    ]
    evidence = [json.loads(serialized) for serialized in serialized_records]
    assert {item["stable_key"] for item in evidence} == {
        f"{runtime_key}/1",
        f"{judge_key}/1",
    }
    assert all(item["response"]["usage"]["total_tokens"] == 168 for item in evidence)
    assert not any(
        "credential" in key.casefold() for item in evidence for key in _all_mapping_keys(item)
    )
    for serialized in serialized_records:
        assert API_KEY not in serialized
        assert BASE_URL not in serialized
        assert "Authorization" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("error_name", ["runtime", "cancelled"])
async def test_provider_failure_keeps_unknown_reservation_and_halts(tmp_path, error_name):
    ledger = ResearchBudgetLedger(tmp_path / f"{error_name}.sqlite3")
    fake = FailingClient(error_name)
    meter = BudgetedAliyunClient(
        ledger=ledger,
        base_url=BASE_URL,
        private_dir=tmp_path / "private",
        client=fake,
    )
    scope_key = f"case/{CASE_ID}/judge"

    with meter.scope(scope_key, _metadata("judge")):
        if error_name == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await meter.acompletion(**_payload())
        else:
            with pytest.raises(
                BudgetedProviderError,
                match="PROVIDER_DISPATCH_UNCONFIRMED",
            ):
                await meter.acompletion(**_payload())

    assert fake.calls == 1
    summary = ledger.summary()
    assert summary["status_counts"][UNKNOWN_OUTCOME] == 1
    assert summary["held_reserved_cny"] == Decimal("5.242880")
    assert summary["actual_settled_cny"] == 0
    assert summary["halted"] is True
    assert len(meter.records) == 1
    attempt = meter.records[0]
    assert attempt["status"] == UNKNOWN_OUTCOME
    assert attempt["usage"] is None
    assert attempt["actual_cny"] is None
    assert attempt["estimated_cny"] == Decimal("5.242880")
    assert attempt["latency_ms"] >= 0

    with meter.scope(
        f"{scope_key}/next",
        _metadata("judge"),
    ):
        with pytest.raises(BudgetHalted):
            await meter.acompletion(**_payload())
    assert fake.calls == 1
    assert len(meter.records) == 1


@pytest.mark.asyncio
async def test_evidence_write_failure_keeps_settled_cost_and_halts(tmp_path, monkeypatch):
    ledger = ResearchBudgetLedger(tmp_path / "evidence-failure.sqlite3")
    fake = RecordingClient(ledger)
    meter = BudgetedAliyunClient(
        ledger=ledger,
        base_url=BASE_URL,
        private_dir=tmp_path / "private",
        client=fake,
    )
    scope_key = f"case/{CASE_ID}/judge"

    def fail_evidence_write(**_kwargs):
        raise OSError("synthetic evidence write failure")

    monkeypatch.setattr(meter, "_write_evidence", fail_evidence_write)
    with meter.scope(scope_key, _metadata("judge")):
        with pytest.raises(
            BudgetedProviderError,
            match="PROVIDER_EVIDENCE_WRITE_FAILED",
        ):
            await meter.acompletion(**_payload())

    summary = ledger.summary()
    assert len(fake.calls) == 1
    assert summary["status_counts"][SETTLED] == 1
    assert summary["held_reserved_cny"] == 0
    assert summary["actual_settled_cny"] == Decimal("0.000606")
    assert summary["occupied_cny"] == Decimal("0.000606")
    assert summary["halted"] is True
    assert summary["halt_reason"] == "PROVIDER_EVIDENCE_WRITE_FAILED"
    assert meter.records[0]["status"] == SETTLED

    with meter.scope(f"{scope_key}/next", _metadata("judge")):
        with pytest.raises(BudgetHalted, match="BUDGET_HALTED"):
            await meter.acompletion(**_payload())
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_missing_scope_and_duplicate_key_never_dispatch(tmp_path):
    ledger = ResearchBudgetLedger(tmp_path / "guards.sqlite3")
    fake = RecordingClient(ledger)
    meter = BudgetedAliyunClient(
        ledger=ledger,
        base_url=BASE_URL,
        private_dir=tmp_path / "private",
        client=fake,
    )
    scope_key = f"case/{CASE_ID}/judge"
    metadata = _metadata("judge")

    with pytest.raises(BudgetedProviderError, match="PROVIDER_SCOPE_REQUIRED"):
        await meter.acompletion(**_payload())
    assert len(fake.calls) == 0
    assert ledger.summary()["dispatch_marks"] == 0
    assert meter.records == []

    with meter.scope(scope_key, metadata):
        await meter.acompletion(**_payload())
    assert len(fake.calls) == 1
    assert len(meter.records) == 1

    with meter.scope(scope_key, metadata):
        with pytest.raises(CallStateConflict, match="LOGICAL_CALL_ALREADY_EXISTS"):
            await meter.acompletion(**_payload())
    assert len(fake.calls) == 1
    assert len(meter.records) == 1
    assert ledger.summary()["dispatch_marks"] == 1


@pytest.mark.asyncio
async def test_role_specific_max_tokens_are_frozen_before_dispatch(tmp_path):
    ledger = ResearchBudgetLedger(tmp_path / "role-token-caps.sqlite3")
    fake = RecordingClient(ledger)
    meter = BudgetedAliyunClient(
        ledger=ledger,
        base_url=BASE_URL,
        private_dir=tmp_path / "private",
        client=fake,
        judge_max_tokens=8_192,
    )
    judge_key = f"case/{CASE_ID}/judge"
    calibration_key = f"calibration/{CASE_ID}/quality"
    solver_key = f"case/{CASE_ID}/solver"
    runtime_key = f"case/{CASE_ID}/runtime"

    for key in (judge_key, calibration_key):
        with meter.scope(key, _metadata("judge")):
            await meter.acompletion(**_payload(max_tokens=8_192))

    with meter.scope(solver_key, _metadata("runtime")):
        with pytest.raises(BudgetedProviderError, match="INVALID_MAX_TOKENS"):
            await meter.acompletion(**_payload(max_tokens=8_192))

    assert len(fake.calls) == 2
    assert ledger.summary()["dispatch_marks"] == 2

    with meter.scope(runtime_key, _metadata("runtime")):
        await meter.acompletion(**_payload(max_tokens=2_048))

    assert [call["max_tokens"] for call in fake.calls] == [8_192, 8_192, 2_048]
    summary = ledger.summary()
    assert summary["status_counts"][SETTLED] == 3
    assert summary["dispatch_marks"] == 3
    assert summary["actual_settled_cny"] == Decimal("0.001818")
    assert summary["held_reserved_cny"] == 0
