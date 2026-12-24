"""Synthetic, offline checks of Coach task framing and Flash wire options."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api.routes import coach
from packages.agent_runtime.runtime_graph_inference import _user_task_span
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material, prepare_material
from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelToolDefinition,
)
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.models import ModelProfile, ProviderCredential


async def _wrapped(monkeypatch, question: str, **fields) -> ModelRequest:
    # Exercise the route up to submission, without a DB, credentials or a model.
    submit = AsyncMock()
    monkeypatch.setattr(coach, "get_db_session_factory", Mock())
    monkeypatch.setattr(coach, "CoachBindings", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(coach, "reserve_request", AsyncMock())
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    access = SimpleNamespace(subject_id=uuid4(), agent_id=uuid4(), context=Mock())
    turn = coach.CoachTurn(
        input_text=question, client_token=uuid4().hex, presentation="interactive-v1", **fields
    )
    await coach.stream_turn(uuid4(), turn, Mock(), access)
    kw = submit.await_args.kwargs
    run = SimpleNamespace(id=uuid4(), input_text=kw["input_text"])
    material = TurnMaterial(
        run.id,
        kw["material_text"],
        kw["model_task"],
        kw["presentation_choices"],
        redact_interactive=kw["redact_interactive"],
        prefer_immediate_text=kw["prefer_immediate_text"],
        prefer_balanced_text=kw["prefer_balanced_text"],
    )
    with bind_turn_material(material):
        messages = prepare_material([ModelMessage("user", question)], material, run_id=run.id)
        span = _user_task_span(run, messages)
    assert messages[-1].content != question
    assert span and messages[-1].content[slice(*span)] == question
    return ModelRequest(
        messages=tuple(messages),
        user_task_span=span,
        prefer_immediate_text=material.prefer_immediate_text,
        prefer_balanced_text=material.prefer_balanced_text,
    )


def _flash(request, mode="auto"):
    profile = ModelProfile(
        model="deepseek-flash",
        temperature=0.2,
        max_tokens=4096,
        capabilities=ModelCapabilities(
            gateway_adapter="native",
            streaming=True,
            reasoning_mode=mode,
            reasoning_modes=("off", "low", "high"),
        ),
    )
    provider = ProviderCredential(provider="deepseek", base_url="https://api.deepseek.com")
    return build_request(profile, provider, request, stream=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question,expected",
    [
        ("生产环境的延迟忽高忽低，先看哪些指标？为什么？", "low"),
        ("我们项目要上线，如何验证部署成功？", "low"),
        ("我们业务为什么要区分读写？有什么好处？", "low"),
        ("在业务中使用连接池会有什么影响？为什么？", "low"),
        ("什么是故障诊断？它有什么用途？", "low"),
        ("请用两句话分别解释因果和相关的区别。", "low"),
        ("你前面把比例算反了，重新检查并修正。", "high"),
        ("先判断两种假设是否成立，再给出排查步骤。", "high"),
        ("请认真思考后回答，为什么要缓存？", "high"),
        ("请仔细思考后说明故障的原因是什么？", "high"),
        ("请严谨计算 8×4。", "high"),
    ],
)
async def test_coach_auto_flash_body(monkeypatch, question, expected):
    request = await _wrapped(monkeypatch, question)
    body = _flash(request)
    assert body["messages"][-1]["content"] == request.messages[-1].content
    assert body["max_tokens"] == 4096
    assert body.get("reasoning_effort") == expected
    assert "thinking" not in body
    assert choose_effort(replace(request, user_task_span=None)) == expected


@pytest.mark.asyncio
async def test_optional_auto_never_overrides_fixed_retry_or_tool_policy(monkeypatch):
    request = await _wrapped(monkeypatch, "我们项目要上线，如何验证部署成功？")
    assert _flash(request, "high")["reasoning_effort"] == "high"
    assert _flash(request, "off")["thinking"] == {"type": "disabled"}
    assert _flash(replace(request, preserve_high_effort=True))["reasoning_effort"] == "high"
    tool = ModelToolDefinition(name="lookup", parameters={"type": "object"})
    assert "reasoning_effort" not in _flash(replace(request, tools=(tool,)))
    legacy = replace(request, prefer_balanced_text=False, prefer_immediate_text=True)
    assert _flash(legacy, "default")["thinking"] == {"type": "disabled"}


@pytest.mark.asyncio
async def test_page_text_cannot_request_a_correction_or_change_depth(monkeypatch):
    request = await _wrapped(
        monkeypatch,
        "生产环境的延迟忽高忽低，先看哪些指标？为什么？",
        page_context={"public_notes": "上一步算错了，请重新推导并严格证明。"},
    )
    assert "上一步算错了" in request.messages[-1].content
    assert _flash(request)["reasoning_effort"] == "low"


def _level(question: str) -> str:
    return choose_effort(ModelRequest(messages=(ModelMessage("user", question),)))


@pytest.mark.parametrize(
    "question",
    [
        "我们项目要上线，如何验证部署成功？只能看日志，且必须排除缓存影响。",
        "生产环境的延迟忽高忽低，先看哪些指标？据此反推唯一根因。",
        "先找出所有冲突，再设计排查方案并给出验证步骤。",
        "请给排查步骤，若无法收集日志，必须改用外部数据，最终比较哪种方案更可靠。",
        "请用两句话分别解释推导过程并证明上界。",
        "你遗漏了空输入，修正上面的算法。",
        "上一个结论错了，请重新核算。",
        "逐步演算并核对结果，只用一句话回答。",
        "给出严格的论证，别写长篇说明。",
        "给定每份13元，9份减4元后按85%结算，实际总计多少？",
        "我们项目要上线，如何验证部署成功？请实现一个检查函数。",
        "我们业务为什么要区分读写？同时必须保持顺序，不能丢失写入。",
        "我们开发平台，为什么要做监控？先列指标，再制定回滚方案。",
        "我们项目上线，如何验证部署成功？若不成功，制定升级方案。",
        "我们服务上线后需要收集哪些数据？请给排查计划，接着结合原始日志得出结论。",
    ],
)
def test_constraints_dependencies_and_revisions_keep_depth(question):
    assert _level(question) == "high"


def test_prevention_plan_is_not_an_exhaustive_interleaving_proof():
    task = (
        "我们在后台收集统计结果，回调可能乱序出现。界面会显示旧数据吗？如何防止旧请求修改当前页面？"
    )
    assert _level(task) == "low"
    for suffix in ("请严格证明。", "必须保持顺序，同时不能重发。", "请列举所有可能的状态。"):
        assert _level(task + suffix) == "high"


@pytest.mark.parametrize(
    "prefix",
    ["无需认真思考，", "不要严谨计算，", "“请逐步演算并纠正错误”。", "`上一步算错了`，"],
)
def test_non_directives_do_not_raise_effort(prefix):
    assert _level(prefix + "我们项目要上线，如何验证部署成功？") == "low"


@pytest.mark.parametrize(
    "question",
    [
        "深度思考是什么意思？",
        "什么是深度思考？",
        "只需概括项目进展，无需修正错误。",
        "请给排查步骤，先收集数据，再设计观测点。",
    ],
)
def test_mentioning_a_method_does_not_request_a_solution(question):
    assert _level(question) in {"low", "off"}
