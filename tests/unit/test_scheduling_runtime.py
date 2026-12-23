"""User-facing decisions and evidence at the native gateway boundary."""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from apps.api import coach_connections
from packages.model_gateway import timing
from packages.model_gateway.adapters.openai_compatible.streaming import stream_response
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.errors import ModelGatewayError


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("如何避免文件重复上传？", "off"),
        ("如何避免重复上传？请详细对比两种设计的取舍。", "low"),
        ("Why does copying a reference affect the original object?", "off"),
        ("How does a database update an index?", "off"),
        ("帮我回一条消息，婉拒这周的聚餐，语气别太生硬。", "off"),
        ("只有十分钟可以选礼物，建议怎么挑？", "off"),
        ("有人说一把锁就一定能避免并发错误，为什么？", "low"),
        ("接口有超时。请严格证明重试和补偿同时发生仍可收敛。", "high"),
        ("十台机器，每台每秒 5 次，最多支持 300 次吗？如何计算？", "high"),
        ("上一种写法为什么有效？", "low"),
        ("同一路程从 20km/h 改为 32km/h，时间变长还是变短？为什么？", "high"),
        ("Speed changed from 8 m/s to 4 m/s. Does travel time double?", "high"),
        ("负载从80%变成40%，工作量不变，耗时怎么变化？", "high"),
        ("HTTP 1.1 到 2.0 的头部压缩怎么理解？", "off"),
        ("为什么要用数据库索引？", "off"),
        ("什么是因果推断？", "off"),
        ("解释日志通常有什么用。", "off"),
        ("这次上线后报警变多了，如何验证到底是负载变化还是这次发布引起的？", "high"),
        ("为什么不能凭一次观察就判断因果？", "high"),
        ("请问 fn(2) 和 fn(3) 的执行结果是什么？", "high"),
        ("这行表达式输出什么：`print(max([1,2]))`？", "high"),
        ("请润色这句话：“请深入分析程序的执行结果”", "off"),
        ("解释这份代码的逻辑并给出反例", "high"),
        ("一个请求耗时 60ms，另一个 30ms，多长时间能全部返回？请分析。", "low"),
    ],
)
def test_focused_requests_and_risky_variants(question, expected):
    req = ModelRequest((ModelMessage("user", question),))
    assert choose_effort(req) == expected


@pytest.mark.asyncio
async def test_connection_observation_stays_inside_physical_attempt():
    span = SimpleNamespace(end=AsyncMock())
    clock = timing.GatewayTiming(span, 0, operation="stream")
    clock.begin("native", "low")
    with clock.bind():
        timing.record_connection(True)
        timing.record_connection(False)
        await clock.end()
        assert span.end.await_args.kwargs["attributes"]["connection_reused"] is True
        clock.begin("native", "low")
        timing.record_connection(1)
    await clock.end(attributes={"connection_reused": True})
    assert "connection_reused" not in span.end.await_args.kwargs["attributes"]


@pytest.mark.asyncio
async def test_damaged_delta_is_not_a_time_sample():
    span = SimpleNamespace(end=AsyncMock())
    clock = timing.GatewayTiming(span, 0, operation="stream")
    clock.begin("native", "off")

    async def source():
        yield b'data: {"choices":[{"delta":{"content":"x","tool_calls":"invalid"}}]}\n\n'

    response = httpx.Response(200, content=source())
    try:
        with clock.bind(), pytest.raises(ModelGatewayError):
            async for _ in stream_response(response, None, None):
                pytest.fail("invalid content released")
    finally:
        await response.aclose()
    await clock.end()
    assert "first_content_ms" not in span.end.await_args.kwargs["attributes"]


@pytest.mark.asyncio
async def test_preconnect_is_nonblocking_single_flight_and_has_no_request_context(monkeypatch):
    identity = ContextVar("identity", default=None)
    seen = []
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def cold():
        seen.append(identity.get())
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(coach_connections, "preconnect_deepseek", cold)
    scope = coach_connections.CoachConnections()
    saved = identity.set("private")
    try:
        scope.prepare()
        await asyncio.wait_for(started.wait(), 1)
        scope.prepare()
        await asyncio.sleep(0)
        await scope.close()
        scope.prepare()
        await asyncio.sleep(0)
        assert stopped.is_set() and seen == [None]
    finally:
        identity.reset(saved)
