"""Exercise real round admission and detached gateway timing with no provider I/O."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest

from packages.agent_runtime import runtime_graph_inference as inference
from packages.model_gateway.contracts import ModelResponse, ModelStreamEvent, ModelStreamEventType
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_ce02_context_overflow import _fixture
from tests.unit.test_provider_egress_binding import _context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,origin", [("stream", "API"), ("sync", "API"), ("sync", "EVALUATION")]
)
@pytest.mark.parametrize("retry", [False, True])
async def test_each_build_ends_before_gateway_prepare_and_generation(
    monkeypatch, mode, origin, retry
):
    fixture = _fixture(mode=mode)
    graph, state = fixture.graph, fixture.state
    profile = state["spec"].model_plan.primary
    context = _context(profile.workspace_id)
    org = context.organization
    principal = org.principal.model_copy(update={"user_id": str(uuid4())})
    graph.context = context.model_copy(
        update={
            "execution_origin": origin,
            "permissions": context.permissions | {"agent_run"},
            "organization": org.model_copy(update={"principal": principal}),
        }
    )
    graph.execution_owner_token = "synthetic"
    graph.run.workspace_id = profile.workspace_id
    graph.run.is_evaluation = origin == "EVALUATION"
    graph._emit = AsyncMock()
    graph.step = AsyncMock()
    now = 0.0
    monkeypatch.setattr(inference, "perf_counter", lambda: now)
    initial, compact = graph._admit_with_handoff, graph._emergency_admission

    async def check_stop():
        nonlocal now
        now += 4

    graph._stop_if_requested = check_stop

    def admit(*args):
        nonlocal now
        now += 0.012
        return initial(*args)

    def readmit(*args):
        nonlocal now
        now += 0.007
        return compact(*args)

    graph._admit_with_handoff = admit
    graph._emergency_admission = readmit
    traces = {}

    async def start_span(name, attributes):
        nonlocal now
        now += 1

        async def end(*, attributes, **_):
            traces.setdefault(name, []).append(attributes)

        return SimpleNamespace(end=end)

    async def credential(context, credential_id):
        nonlocal now
        now += 2
        return SimpleNamespace(
            id=credential_id,
            workspace_id=profile.workspace_id,
            provider=profile.provider,
            enabled=True,
            base_url=None,
        )

    calls = []

    async def complete(profile, credential, request):
        nonlocal now
        now += 3
        calls.append(request)
        if retry and len(calls) == 1:
            raise ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
            )
        return ModelResponse(content="finished", provider=credential.provider, model=profile.model)

    async def stream(profile, credential, request):
        response = await complete(profile, credential, request)
        yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=response.content)
        yield ModelStreamEvent(ModelStreamEventType.COMPLETED, response=response)

    sink = SimpleNamespace(start_span=start_span)
    gateway = ModelGatewayService(
        SimpleNamespace(get_provider_credential=AsyncMock(side_effect=credential)),
        SimpleNamespace(complete=AsyncMock(side_effect=complete), stream=stream),
        trace_sink=sink,
    )
    governance = SimpleNamespace(
        pilot_attempt=AsyncMock(return_value=None),
        model_dispatch_scope=AsyncMock(return_value="scope"),
    )
    graph.service = SimpleNamespace(
        _authoritative_run_context=AsyncMock(return_value=graph.context),
        session_factory=AsyncMock,
        model_gateway_factory=lambda _: gateway,
        trace_sink=sink,
        run_governance=governance,
    )
    result = await graph.model(state)
    assert result["final_output"] == "finished"
    expected = [12, 7] if retry else [12]
    for name in ("agent.context_budget", "model.generate"):
        assert [item["context_build_ms"] for item in traces[name]] == pytest.approx(expected)
    assert len(calls) == len(expected)
    assert gateway.adapter.complete.await_count == (len(expected) if mode == "sync" else 0)
    gateway.repository.get_provider_credential.assert_awaited_once()
    assert governance.model_dispatch_scope.await_count == int(origin == "EVALUATION")
    # Every physical send rechecks the actor, including a compacted retry.
    # Evaluation also revalidates its context binding before each dispatch.
    checks_per_attempt = 2 if origin == "EVALUATION" else 1
    assert graph.service._authoritative_run_context.await_args_list == [
        call(graph.context, graph.run)
    ] * (len(expected) * checks_per_attempt)
    assert all("context_build_ms" not in call.args[1] for call in graph._emit.await_args_list)
    deltas = [
        call.args[1]["delta"]
        for call in graph._emit.await_args_list
        if call.args[0] is inference.AgentEventType.MESSAGE_DELTA
    ]
    assert deltas == (["finished"] if mode == "stream" else [])


@pytest.mark.asyncio
async def test_legacy_gateway_without_prepare_or_timing_hook():
    fixture = _fixture()
    gateway = SimpleNamespace(
        generate_resolved=AsyncMock(
            return_value=ModelResponse(content="ok", provider="test", model="m")
        )
    )
    sink = SimpleNamespace(start_span=AsyncMock(return_value=SimpleNamespace(end=AsyncMock())))
    fixture.graph.service = SimpleNamespace(
        session_factory=AsyncMock, model_gateway_factory=lambda _: gateway, trace_sink=sink
    )
    assert (await fixture.graph.model(fixture.state))["final_output"] == "ok"
    gateway.generate_resolved.assert_awaited_once()
    assert sink.start_span.await_args.args[1]["context_build_ms"] >= 0
