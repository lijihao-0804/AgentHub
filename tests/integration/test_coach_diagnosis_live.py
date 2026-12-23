"""Inspect the native wire request for a published Coach. No live provider or grading."""

import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.integration.test_coach_budget_publish import _pin
from tests.integration.test_coach_code import _open, _submit
from tests.integration.test_coach_gateway_publish import _baseline, _upgrade
from tests.integration.test_coach_http import (
    TEST_DATABASE_URL,
    CoachTransport,
    db_factory,
    migrated_database,
)
from tests.unit.test_provider_http_egress import _stream_body

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest_asyncio.fixture
async def ask(db_factory, monkeypatch):
    settings, _, second = await _baseline(db_factory)
    version = await _upgrade(db_factory, settings, _pin(second))
    assert version.resolved_spec["model"]["capabilities"]["gateway_adapter"] == "native"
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

    wire = []

    def dispatch(request):
        body = json.loads(request.content)
        wire.append((request.method, request.url.path, body))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(_stream_body(body["model"])),
        )

    adapter = NativeProviderAdapter(
        egress_transport_factory=lambda *_: httpx.MockTransport(dispatch)
    )
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    app.state.coach_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter=adapter),
        thread_context_provider=SqlAlchemyThreadContextProvider(db_factory),
        **run_policies(),
    )
    headers = {"Authorization": "Bearer " + token, "X-Coach-Subject": str(uuid4())}
    async with httpx.AsyncClient(
        transport=CoachTransport(app=app), base_url="http://test"
    ) as client:

        async def send(question):
            path, _ = await _open(client, headers)
            turn = {
                "input_text": question,
                "client_token": uuid4().hex,
                "presentation": "interactive-v1",
            }
            run, _ = await _submit(client, headers, path, turn)
            # SSE stops at the terminal frame, before the producer releases its lease.
            hub = app.state.coach_run_service.stream_registry.get(run)
            if hub is not None:
                await hub.wait_closed()
            ((method, endpoint, body),) = wire
            wire.clear()
            assert method == "POST" and endpoint.endswith("/chat/completions")
            assert body["stream"] is True and body["model"] == "deepseek-flash"
            (task,) = [m["content"] for m in body["messages"] if m["role"] == "user"]
            assert task.count(question) == 1
            # A word in the learner's own question cannot satisfy a policy assertion.
            return task.replace(question, "")

        yield send


_INCIDENT = ("记录者", "实际生效", "缺失")
_COMPARISON = ("单改变量", "独立基准", "排除判据")


async def test_incident_requires_boundary_evidence(ask):
    task = await ask("发券系统的日志里有三次发送记录，只有两张回执。能确定重复发券了吗？如何排查？")
    assert all(word in task for word in _INCIDENT)
    assert not any(word in task for word in _COMPARISON)


async def test_comparison_requires_independent_controls(ask):
    task = await ask("监控发现新旧版本的峰值不同。如何排查是机器差异还是版本变化？")
    assert all(word in task for word in _COMPARISON)
    assert "实际生效" not in task


async def test_technical_evidence_marks_unsupported_claims(ask):
    task = await ask("请解释 Java 中 volatile 为什么不能保证 i++ 的原子性？")
    assert task.count("以下为核对资料") == 1
    note = task.split("以下为核对资料")[1].splitlines()[0]
    warning, facts = note.split("[", 1)
    assert "未获支持" in warning
    assert any("AtomicInteger" in fact for fact in json.loads("[" + facts))


async def test_counterexample_must_preserve_premises(ask):
    task = await ask("如果两次查询结果相同，是否必然说明期间没有写入？请给出一个反例。")
    assert "满足全部前提" in task and "反例" in task
    assert "不追加例子" not in task


async def test_request_for_examples_overrides_explanation_only(ask):
    question = "倒扣的杯子放入水中，纸却没湿，这是怎么回事？"
    assert "不另举数字" in await ask(question)
    expanded = await ask(question + "请详细解释并举一个例子。")
    assert "按要求展开" in expanded and "不另举数字" not in expanded
    assert "例子须满足全部题设" in expanded and "不追加例子" not in expanded


async def test_quoted_investigation_is_not_a_diagnosis(ask):
    task = await ask("帮我改写一句短信：“只有一条发送日志，如何排查是新旧版本还是机器差异？”")
    assert not any(word in task for word in (*_INCIDENT, *_COMPARISON))
    assert "核实附带断言" not in task and "以下为核对资料" not in task


async def test_verdict_only_does_not_override_explicit_example(ask):
    question = "确认订单之后，物流单就一定已经创建了吗？"
    short = await ask(question)
    assert "不追加例子或建议" in short
    example = await ask(question + "请举一个例子。")
    assert "不追加例子" not in example and "不另举数字" not in example
    assert "例子优先用题设" in example


async def test_measurement_example_is_hypothetical_not_an_observation(ask):
    task = await ask("退货件数减少了，但发货总量也降了。怎么判断退货率是否改善？请给个例子。")
    assert "同一口径" in task and "勿编造观测" in task
    assert "明确是假设" in task and "避免追加定律、假想数据或例子" not in task


async def test_detailed_comparison_retains_controls_without_terse_cap(ask):
    task = await ask(
        "两个接口一起升级后吞吐量下降，如何验证是前端还是后端引起的？请详细分析并举例。"
    )
    assert all(word in task for word in _COMPARISON)
    assert "按要求展开" in task and "每点一两句" not in task
    assert "例子须满足全部题设" in task
