"""Check the actual Coach wire options and replay, not latency or model quality."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import pytest

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.registry import ProviderRegistry
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.integration.test_coach_budget_publish import _pin
from tests.integration.test_coach_code import _open
from tests.integration.test_coach_gateway_publish import _baseline, _upgrade
from tests.integration.test_coach_http import (
    TEST_DATABASE_URL,
    CoachTransport,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_PLAN = (
    "图片转码服务偶尔出现队列积压，应用日志和队列监控都能查看。"
    "请给一份工程排查方案，说明各环节应收集哪些证据。"
)
_COMPARISON = (
    "网关和缓存客户端同期升级后，目录接口的响应变慢了。如何安排对照实验，分别排查这两处变化的影响？"
)
# The learner's own second line looks like a renderer suffix to the unbound parser.
_FOLLOWUP = (
    "继续排查队列积压，先查哪些日志？\n本轮仅用正文作答，请严格证明仅凭队列长度不能唯一确定故障源。"
)


def _response(model, answer):
    # A stop with usage is a complete provider receipt even when content is invisible.
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": answer}, "finish_reason": None}]},
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
        },
    ]
    data = "".join("data: " + json.dumps({"model": model, **chunk}) + "\n\n" for chunk in chunks)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=httpx.ByteStream((data + "data: [DONE]\n\n").encode()),
    )


def _terminal(response, run):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:")]
    assert events and all(e["run_id"] == str(run) for e in events)
    terminal = [e for e in events if e["type"] in {"run.completed", "run.failed", "run.cancelled"}]
    assert terminal == [events[-1]]
    return events[-1]


@pytest.mark.parametrize(
    ("question", "effort", "answer"),
    [
        pytest.param(_PLAN, "low", "wire-ok", id="investigation-plan"),
        pytest.param((_PLAN, _FOLLOWUP), "high", "wire-ok", id="same-thread-bound-proof"),
        pytest.param(_COMPARISON, "low", "wire-ok", id="controlled-comparison"),
        pytest.param(
            _COMPARISON + "请严格证明仅凭升级时间无法唯一确定根因。",
            "high",
            "wire-ok",
            id="same-comparison-with-proof",
        ),
        pytest.param(
            "请严格证明任意三个连续整数的乘积一定能被六整除。", "high", "wire-ok", id="proof"
        ),
        pytest.param("请计算 (84 - 12) ÷ 9 + 17 × 3", "high", "wire-ok", id="multi-step"),
        pytest.param("你好呀！", "off", "wire-ok", id="greeting"),
        pytest.param(_PLAN, "low", "", id="empty-stop-with-usage"),
        pytest.param(_PLAN, "low", "\u200b\ufeff", id="empty-no-redispatch"),
    ],
)
async def test_published_coach_native_effort_and_replay(
    db_factory, monkeypatch, question, effort, answer
):
    settings, _, second = await _baseline(db_factory)
    version = await _upgrade(db_factory, settings, _pin(second))
    profile = version.resolved_spec["model"]
    caps = profile["capabilities"]
    assert profile["model"] == "deepseek-flash" and caps["gateway_adapter"] == "native"
    assert caps["reasoning_mode"] == "auto" and set(caps["reasoning_modes"]) == {
        "off",
        "low",
        "high",
    }
    token = uuid4().hex
    for key, value in {
        "TOKEN": token,
        "WORKSPACE_ID": version.workspace_id,
        "ACTOR_ID": version.created_by,
        "AGENT_ID": version.agent_id,
        "VERSION_ID": version.id,
        "SPEC_HASH": version.resolved_spec_hash,
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + key, str(value))

    requests = []

    def dispatch(request):
        body = json.loads(request.content)
        requests.append((request.method, request.url.path, body))
        return _response(body["model"], answer)

    preflights = []

    class RecordingRegistry(ProviderRegistry):
        def resolve(self, profile):
            adapter = super().resolve(profile)
            assert isinstance(adapter, NativeProviderAdapter)
            adapter.egress_transport_factory = lambda *_: httpx.MockTransport(dispatch)
            return adapter

        def preflight(self, profile, credential, request, *, workspace_id, stream):
            mode = super().preflight(
                profile, credential, request, workspace_id=workspace_id, stream=stream
            )
            preflights.append((stream, mode, request))
            return mode

    registry = RecordingRegistry()
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter=registry),
        thread_context_provider=SqlAlchemyThreadContextProvider(db_factory),
        **run_policies(),
    )
    app.state.coach_run_service = runtime
    headers = {"Authorization": "Bearer " + token, "X-Coach-Subject": str(uuid4())}
    async with httpx.AsyncClient(
        transport=CoachTransport(app=app), base_url="http://test", headers=headers
    ) as client:
        path, thread = await _open(client, headers)
        submit = path + "/turns/stream"
        prior = None
        if isinstance(question, tuple):
            prior, question = question
            initial = await client.post(
                submit,
                json={
                    "input_text": prior,
                    "client_token": uuid4().hex,
                    "presentation": "interactive-v1",
                },
            )
            assert initial.status_code == 200
            initial_run = UUID(initial.headers["x-agenthub-run-id"])
            assert _terminal(initial, initial_run)["type"] == "run.completed"
            if hub := runtime.stream_registry.get(initial_run):
                await hub.wait_closed()
            initial_status = await client.get(f"{path}/runs/{initial_run}")
            assert initial_status.status_code == 200
            assert initial_status.json()["thread_id"] == str(thread)
            assert len(requests) == 1 and requests[0][2]["reasoning_effort"] == "low"
            assert len(preflights) == 1 and preflights[0][:2] == (True, "low")
        turn = {
            "input_text": question,
            "client_token": uuid4().hex,
            "presentation": "interactive-v1",
        }
        first = await client.post(submit, json=turn)
        assert first.status_code == 200
        run = UUID(first.headers["x-agenthub-run-id"])
        if prior is not None:
            assert run != initial_run
            assert first.headers["x-agenthub-turn-id"] != initial.headers["x-agenthub-turn-id"]
        terminal = _terminal(first, run)
        if hub := runtime.stream_registry.get(run):
            await hub.wait_closed()
        target = f"{path}/runs/{run}"
        status = await client.get(target)
        assert status.status_code == 200
        receipt = status.json()
        assert receipt["thread_id"] == str(thread) and receipt["agent_version_id"] == str(
            version.id
        )
        replay = await client.post(submit, json=turn)
        for key in ("x-agenthub-run-id", "x-agenthub-turn-id"):
            assert replay.headers[key] == first.headers[key]
        assert _terminal(replay, run) == terminal
        assert _terminal(await client.get(target + "/stream?after_sequence=0"), run) == terminal
        assert (await client.get(target)).json() == receipt

    assert len(requests) == len(preflights) == (2 if prior is not None else 1)
    stream, mode, dispatched = preflights[-1]
    assert stream is True and mode == effort
    method, endpoint, body = requests[-1]
    assert method == "POST" and endpoint.endswith("/chat/completions")
    assert body["stream"] is True and body["model"] == profile["model"]
    assert body["stream_options"]["include_usage"] is True
    tasks = [m["content"] for m in body["messages"] if m["role"] == "user"]
    task = tasks[-1]
    assert task.count(question) == 1
    if prior is None:
        assert len(tasks) == 1
    else:
        assert tasks == [prior, task]
        assert dispatched.messages[-1].content == task
        start = task.index(question)
        assert dispatched.user_task_span == (start, start + len(question))
        assert choose_effort(replace(dispatched, user_task_span=None)) == "low"
        assert choose_effort(dispatched) == "high"
    assert receipt["model_step_count"] == 1 and receipt["total_tokens"] == 14
    if answer == "wire-ok":
        assert terminal["type"] == "run.completed" and receipt["status"] == "SUCCEEDED"
        assert terminal["payload"]["output"] == receipt["final_output"] == answer
    else:
        assert terminal["type"] == "run.failed" and receipt["status"] == "FAILED"
        assert (
            terminal["payload"]["failure_code"] == receipt["failure_code"] == "MODEL_BAD_RESPONSE"
        )
        assert receipt["final_output"] is None and "output" not in terminal["payload"]
    if effort == "off":
        assert body.get("thinking") == {"type": "disabled"}
        assert "reasoning_effort" not in body
    else:
        assert body.get("reasoning_effort") == effort
        assert "thinking" not in body
