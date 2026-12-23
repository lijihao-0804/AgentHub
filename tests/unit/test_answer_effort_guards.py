"""Fresh synthetic boundaries checked after native HTTP serialization."""

import json

import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelCapabilities, ModelMessage, ModelRequest
from packages.model_gateway.egress import ProviderEgressPolicy
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _profile,
    _stream_body,
)

# Each acceptable level must be explicit. Missing options leave the route at
# provider default and cannot demonstrate either a floor or a ceiling.
_REASON = ("low", "high")
_ROUTINE = ("off", "low")
_CASES = [
    pytest.param(
        "双(x)是x的两倍，增(x)是x加三，求增(双(增(四)))。",
        _REASON,
        id="nested-words",
    ),
    pytest.param("栈底到顶为甲乙丙，弹两次，压丁，把栈顶移到底，栈顶是谁？", _REASON, id="stack"),
    pytest.param("令 f(x)=x²-1，g(x)=2x+3，求 g(f(g(-2)))。", _REASON, id="nested"),
    pytest.param("甲比乙早，丙紧挨甲之后，丁在乙之前且晚于丙。写出四人顺序。", _REASON, id="order"),
    pytest.param(
        "两台炉各放一盘，甲烤完才烤乙，丙和乙错开，三盘各用半小时。九点开工，最早几点收工？",
        _REASON,
        id="schedule",
    ),
    pytest.param(
        "副本落后时读到了旧值，切回主库仍旧。还缺哪条观测才能区分缓存和写入未提交？",
        _REASON,
        id="observations",
    ),
    pytest.param(
        "关掉压缩后尾延迟回落，同期流量也回落。凭什么认定是压缩惹的祸？", _REASON, id="confounder"
    ),
    pytest.param(
        "给定三批货分别为12、19、24件，每箱最多装8件，禁止混批，至少要多少箱？",
        ("high",),
        id="capacity",
    ),
    pytest.param("没有风，可吊灯在摇。能给同学讲讲怎么回事？", _REASON, id="explain-to-person"),
    pytest.param("玻璃明明透明，斜着看却像镜子，怎么回事？", _REASON, id="paradox"),
    pytest.param("请帮我改写：明明不热却开冷气。", _ROUTINE, id="paradox-edit"),
    pytest.param("你好呀，周末愉快！", ("off",), id="chat"),
    pytest.param("为什么保温杯的真空层能减少传热？", _ROUTINE, id="insulation"),
    pytest.param("解释一下 HTTP 304 为什么能减少传输量。", _ROUTINE, id="status"),
    pytest.param("为什么 1 小时可以写成 60 分钟？", _ROUTINE, id="units"),
    pytest.param("我用的是 2.1.4 版，怎么把时间改成 24 小时制？", _ROUTINE, id="version"),
    pytest.param("帮我写一句明天 9 点开会的提醒，最多 20 字。", _ROUTINE, id="reminder"),
    pytest.param("怎么把每页打印 2 张改成每页打印 4 张？", _ROUTINE, id="print-setting"),
]

_ROUTES = [
    pytest.param(
        "deepseek",
        "https://api.deepseek.com",
        "deepseek-flash",
        {
            "off": {"thinking": {"type": "disabled"}},
            "low": {"reasoning_effort": "low"},
            "high": {"reasoning_effort": "high"},
        },
        id="flash",
    ),
    pytest.param(
        "openai-compatible",
        "https://synthetic.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        "deepseek-v4.1-flash-1214",
        {
            "off": {"enable_thinking": False},
            "low": {"enable_thinking": True, "reasoning_effort": "low"},
            "high": {"enable_thinking": True, "reasoning_effort": "high"},
        },
        id="beijing",
    ),
    pytest.param(
        "openai",
        "https://api.openai.com/v1",
        "gpt-5.2",
        {
            "off": {"reasoning_effort": "none"},
            "low": {"reasoning_effort": "low"},
            "high": {"reasoning_effort": "high"},
        },
        id="openai",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,base,model,options", _ROUTES)
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "complete"])
@pytest.mark.parametrize("task,allowed", _CASES)
async def test_auto_answer_wire_effort(provider, base, model, options, stream, task, allowed):
    profile, credential = _profile(provider, base_url=base, model=model)
    profile.temperature = 1
    profile.capabilities = ModelCapabilities(
        gateway_adapter="native",
        streaming=True,
        reasoning_mode="auto",
        reasoning_modes=("off", "low", "high"),
    )
    calls = []

    def capture(request):
        calls.append((request.method, str(request.url), json.loads(request.content)))
        if stream:
            return httpx.Response(
                200, content=_stream_body(model), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ]
            },
        )

    adapter = NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(capture),
    )
    prefix = "学习者本轮请求：\n"
    content = prefix + task + "\n\n仅用一句话回答本轮问题。"
    request = ModelRequest(
        messages=(ModelMessage("user", content),),
        user_task_span=(len(prefix), len(prefix) + len(task)),
        prefer_immediate_text=True,
    )
    if stream:
        async for _ in adapter.stream(profile, credential, request):
            pass
    else:
        await adapter.complete(profile, credential, request)

    ((method, url, body),) = calls
    assert (method, url) == ("POST", base + "/chat/completions")
    assert body["stream"] is stream and body["model"] == model
    assert body["messages"] == [{"role": "user", "content": content}]
    assert {"prefer_immediate_text", "user_task_span", "reasoning_mode"}.isdisjoint(body)
    keys = {"reasoning_effort", "thinking", "enable_thinking"}
    sent = {k: body[k] for k in keys.intersection(body)}
    assert sent in [options[level] for level in allowed]
