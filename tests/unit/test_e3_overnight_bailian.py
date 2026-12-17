from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from benchmarks.experiments.bailian_protocol import BAILIAN_MODEL
from benchmarks.experiments.e3_support_optimization.bailian_budget import (
    BudgetedE3BailianAdapter,
    E3ModelBudget,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    AttemptClassification,
    OvernightE3BailianAdapter,
    ProviderRequestSkipped,
)
from packages.model_gateway.adapters.litellm.adapter import openai_compatible_model_input
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.run_budget_adapter import (
    ModelAttemptBudgetError,
    ModelAttemptKind,
)

_ALIYUN_BASE_URL = (
    "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
)


class _SequenceClient:
    def __init__(self, outcomes, *, on_call=None) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.on_call = on_call

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call is not None:
            self.on_call(len(self.calls))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _route():
    workspace_id = uuid4()
    credential = ProviderCredential(
        id=uuid4(),
        workspace_id=workspace_id,
        provider="openai-compatible",
        name="bailian",
        secret="not-output",
        base_url=_ALIYUN_BASE_URL,
    )
    profile = ModelProfile(
        id=uuid4(),
        workspace_id=workspace_id,
        provider_credential_id=credential.id,
        model=BAILIAN_MODEL,
        temperature=Decimal("0"),
        max_tokens=64,
        timeout_seconds=Decimal("12"),
    )
    request = ModelRequest(
        messages=(ModelMessage(role="user", content="Reply with OK."),)
    )
    return workspace_id, profile, credential, request


def _payload(*, include_usage: bool = True) -> dict:
    payload = {
        "id": "response-1",
        "choices": [
            {
                "message": {"content": "OK"},
                "finish_reason": "stop",
            }
        ],
    }
    if include_usage:
        payload["usage"] = {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        }
    return payload


def _error(status_code: int | None = None, *, error_type=RuntimeError, message="failure"):
    error = error_type(message)
    if status_code is not None:
        error.status_code = status_code
    return error


async def _reserve_initial(budget, workspace_id, profile, request):
    run_id = uuid4()
    bound = budget.for_run(
        SimpleNamespace(workspace_id=workspace_id, id=run_id),
        0,
    )
    reservation = await bound.reserve_attempt(
        SimpleNamespace(workspace_id=str(workspace_id)),
        profile,
        request,
        provider="openai-compatible",
        operation="generate",
        profile_index=0,
        attempt_index=0,
        attempt_kind=ModelAttemptKind.MAIN_MODEL,
    )
    request_bytes = len(
        json.dumps(openai_compatible_model_input(request), ensure_ascii=True)
    )
    upper_micros = (request_bytes + 2048) * 2 + profile.max_tokens * 8
    return run_id, bound, reservation, upper_micros


def _attempt_rows(path) -> list[tuple[str, int, int | None, str]]:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT id, held, actual, status FROM attempt ORDER BY rowid"
        ).fetchall()


@pytest.mark.asyncio
async def test_retries_with_fixed_waits_and_one_hold_per_physical_attempt(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    run_id, _, _, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    observed_holds = []

    def assert_reserved_before_send(call_number: int) -> None:
        rows = _attempt_rows(budget.path)
        observed_holds.append((call_number, len(rows), rows[-1][3]))

    client = _SequenceClient(
        [
            _error(429),
            _error(503),
            _error(error_type=TimeoutError),
            _payload(),
        ],
        on_call=assert_reserved_before_send,
    )
    sleeps: list[float] = []
    events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    adapter = OvernightE3BailianAdapter(
        budget,
        client,
        sleep=fake_sleep,
        on_attempt=events.append,
    )

    response = await adapter.complete(profile, credential, request)

    assert observed_holds == [(1, 1, "RESERVED"), (2, 2, "RESERVED"),
                              (3, 3, "RESERVED"), (4, 4, "RESERVED")]
    assert sleeps == [2.0, 6.0, 15.0]
    assert len(client.calls) == 4
    assert all(call["num_retries"] == 0 for call in client.calls)
    assert all(
        call["extra_body"] == {"enable_thinking": False} for call in client.calls
    )
    assert response.content == "OK"
    assert response.usage is not None and response.usage.total_tokens == 15
    assert response.cost_estimate is not None
    assert response.cost_estimate.amount == Decimal("0.00006")

    rows = _attempt_rows(budget.path)
    assert [row[0] for row in rows] == [
        f"{run_id}/round-0",
        f"{run_id}/round-0#attempt=1",
        f"{run_id}/round-0#attempt=2",
        f"{run_id}/round-0#attempt=3",
    ]
    assert [row[1] for row in rows] == [upper_micros] * 4
    assert [row[2] for row in rows] == [None, None, None, 60]
    assert [row[3] for row in rows] == [
        "UNKNOWN",
        "UNKNOWN",
        "UNKNOWN",
        "SETTLED",
    ]
    summary = budget.summary()
    assert summary["by_state"]["UNKNOWN"]["requests"] == 3
    assert summary["by_state"]["SETTLED"]["requests"] == 1
    assert Decimal(summary["occupied_cny"]) == (
        Decimal(upper_micros * 3 + 60) / Decimal(1_000_000)
    )
    assert [
        (event["attempt"], event["classification"], event["error_code"],
         event["will_retry"], event["retry_delay_seconds"])
        for event in events
    ] == [
        (0, "RETRY", "MODEL_RATE_LIMITED", True, 2.0),
        (1, "RETRY", "MODEL_PROVIDER_UNAVAILABLE", True, 6.0),
        (2, "RETRY", "MODEL_TIMEOUT", True, 15.0),
        (3, "SETTLED", None, False, None),
    ]


@pytest.mark.asyncio
async def test_exhausted_retries_keep_all_unknown_holds(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    _, _, _, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    client = _SequenceClient([_error(503), _error(503), _error(503),
                              _error(503), _payload()])
    sleeps: list[float] = []
    events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    adapter = OvernightE3BailianAdapter(
        budget,
        client,
        sleep=fake_sleep,
        on_attempt=events.append,
    )

    with pytest.raises(ModelGatewayError) as raised:
        await adapter.complete(profile, credential, request)

    assert raised.value.code is ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
    assert raised.value.retryable is True
    assert len(client.calls) == 4
    assert len(client.outcomes) == 1
    assert sleeps == [2.0, 6.0, 15.0]
    rows = _attempt_rows(budget.path)
    assert len(rows) == 4
    assert all(row[1] == upper_micros and row[2] is None for row in rows)
    assert [row[3] for row in rows] == ["UNKNOWN"] * 4
    assert budget.summary()["by_state"]["UNKNOWN"]["requests"] == 4
    assert [event["classification"] for event in events] == [
        "RETRY",
        "RETRY",
        "RETRY",
        "EXHAUSTED",
    ]


@pytest.mark.asyncio
async def test_http_400_is_not_retried_and_is_classified_skipped(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    _, bound, reservation, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    client = _SequenceClient([_error(400), _payload()])
    sleeps: list[float] = []
    events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    adapter = OvernightE3BailianAdapter(
        budget,
        client,
        sleep=fake_sleep,
        on_attempt=events.append,
    )

    with pytest.raises(ProviderRequestSkipped) as raised:
        await adapter.complete(profile, credential, request)

    assert isinstance(raised.value, ModelGatewayError)
    assert raised.value.code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    assert raised.value.retryable is False
    assert raised.value.status_code == 400
    assert raised.value.classification is AttemptClassification.SKIPPED
    assert len(client.calls) == 1
    assert len(client.outcomes) == 1
    assert sleeps == []
    assert _attempt_rows(budget.path) == [
        (reservation.attempt_identity, upper_micros, None, "SKIPPED")
    ]
    assert budget.summary()["by_state"]["SKIPPED"]["requests"] == 1
    assert Decimal(budget.summary()["occupied_cny"]) == (
        Decimal(upper_micros) / Decimal(1_000_000)
    )
    assert events == [{
        "run_id": str(reservation.run_id),
        "attempt_identity": reservation.attempt_identity,
        "attempt": 0,
        "classification": "SKIPPED",
        "retryable": False,
        "error_code": "MODEL_BAD_RESPONSE",
        "http_status": 400,
        "will_retry": False,
        "retry_delay_seconds": None,
    }]

    await bound.mark_unknown_outcome(reservation)
    assert _attempt_rows(budget.path)[0][3] == "SKIPPED"


@pytest.mark.asyncio
async def test_error_after_provider_settlement_is_not_retried(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    _, _, _, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    client = _SequenceClient([_payload(), _payload()])
    sleeps: list[float] = []
    events: list[dict] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def failing_guard(_response):
        raise ModelGatewayError(
            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
            retryable=True,
        )

    adapter = OvernightE3BailianAdapter(
        budget,
        client,
        reply_guard=failing_guard,
        sleep=fake_sleep,
        on_attempt=events.append,
    )

    with pytest.raises(ModelGatewayError) as raised:
        await adapter.complete(profile, credential, request)

    assert raised.value.code is ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
    assert raised.value.retryable is True
    assert len(client.calls) == 1
    assert len(client.outcomes) == 1
    assert sleeps == []
    assert _attempt_rows(budget.path) == [
        (f"{events[0]['run_id']}/round-0", upper_micros, 60, "SETTLED")
    ]
    assert [event["classification"] for event in events] == ["SETTLED"]


@pytest.mark.asyncio
async def test_missing_usage_after_provider_response_is_not_retried(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    _, _, _, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    client = _SequenceClient([_payload(include_usage=False), _payload()])
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    adapter = OvernightE3BailianAdapter(budget, client, sleep=fake_sleep)

    with pytest.raises(ModelAttemptBudgetError, match="usage"):
        await adapter.complete(profile, credential, request)

    assert len(client.calls) == 1
    assert len(client.outcomes) == 1
    assert sleeps == []
    assert _attempt_rows(budget.path)[0] == (
        _attempt_rows(budget.path)[0][0],
        upper_micros,
        None,
        "UNKNOWN",
    )


@pytest.mark.asyncio
async def test_cancellation_during_physical_attempt_keeps_unknown_hold(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    _, _, _, upper_micros = await _reserve_initial(
        budget, workspace_id, profile, request
    )
    started = asyncio.Event()

    class _HangingClient:
        def __init__(self) -> None:
            self.calls = 0

        async def acompletion(self, **kwargs):
            self.calls += 1
            started.set()
            await asyncio.Event().wait()

    client = _HangingClient()
    adapter = OvernightE3BailianAdapter(budget, client)
    task = asyncio.create_task(adapter.complete(profile, credential, request))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.calls == 1
    assert _attempt_rows(budget.path) == [
        (_attempt_rows(budget.path)[0][0], upper_micros, None, "UNKNOWN")
    ]
    assert budget.summary()["by_state"]["UNKNOWN"]["requests"] == 1


@pytest.mark.asyncio
async def test_existing_budgeted_adapter_remains_single_attempt_by_default(tmp_path):
    budget = E3ModelBudget(tmp_path / "budget.sqlite3", experiment_id="overnight")
    workspace_id, profile, credential, request = _route()
    await _reserve_initial(budget, workspace_id, profile, request)
    client = _SequenceClient([_error(429), _payload()])

    with pytest.raises(ModelGatewayError) as raised:
        await BudgetedE3BailianAdapter(budget, client).complete(
            profile, credential, request
        )

    assert raised.value.code is ModelGatewayErrorCode.MODEL_RATE_LIMITED
    assert len(client.calls) == 1
    assert len(client.outcomes) == 1
