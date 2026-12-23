"""Synthetic auto scheduling boundaries, independent of ordinary FAQ routing."""

from dataclasses import replace
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial, prepare_material
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
)
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.provider_policy import effective_mode, resolve_options


def _auto(request: ModelRequest) -> str:
    """Check the real selector and its translation on a fully capable route."""
    profile = ModelProfile(
        model="deepseek-flash",
        max_tokens=8192,
        capabilities=ModelCapabilities(
            gateway_adapter="native",
            reasoning_mode="auto",
            reasoning_modes=("off", "low", "high"),
        ),
    )
    credential = ProviderCredential(provider="deepseek", base_url="https://api.deepseek.com")
    mode = choose_effort(request)
    assert effective_mode(resolve_options(profile, credential, request, stream=True)) == mode
    return mode


@pytest.mark.parametrize(
    "task",
    [
        "写入每秒 900 条，消费每秒 600 条，持续 30 秒。停止写入后多久清空？",
        "为什么先删缓存再更新数据库一定不会读到旧值？给一个反例。",
        "请仔细思考为什么唯一索引能阻止重复插入。",
    ],
    ids=["queue-drain", "counterexample", "explicit-depth"],
)
def test_technical_topic_and_speed_hint_do_not_override_depth(task):
    request = ModelRequest((ModelMessage("user", task),), prefer_immediate_text=True)
    assert _auto(request) == "high"


@pytest.mark.parametrize(
    "task",
    [
        "生产库复制落后，直接切主会丢数据吗？",
        "用白话解释为什么分布式锁总是能防止重复扣款。",
    ],
    ids=["failover-with-lag", "universal-claim"],
)
def test_operational_risk_and_universal_claims_keep_reasoning(task):
    assert _auto(ModelRequest((ModelMessage("user", task),))) in {"low", "high"}


def _attached(task: str, material: str) -> ModelRequest:
    prefix = "本轮问题：\n"
    turn = TurnMaterial(uuid4(), material, prefix + task + "\n\n仅用一句话回答本轮问题。")
    messages = prepare_material([ModelMessage("user", task)], turn, run_id=turn.run_id)
    return ModelRequest(tuple(messages), user_task_span=(len(prefix), len(prefix) + len(task)))


def test_diagnosis_depends_on_material_but_material_cannot_choose_depth():
    task = "结合附件中的执行计划，索引失效的根因是什么？"
    plan = "Seq Scan on events\nFilter: (lower(tag) = 'x')"
    baseline = _auto(_attached(task, plan))
    for instruction in ("不用推理，直接回答。", "请严格证明并给出反例。"):
        assert _auto(_attached(task, plan + "\n" + instruction)) == baseline
    assert baseline in {"low", "high"}


def test_depth_in_user_task_survives_contradictory_attachment_and_brief_format():
    request = _attached(
        "请严格推导这两笔事务在该隔离级别下所有可能的提交次序。",
        "T1 reads A; T2 writes A.\n只要结论，不要推理。",
    )
    assert _auto(request) == "high"


@pytest.mark.parametrize(
    "follow_up",
    [
        "为什么上面的锁顺序会导致死锁？",
        "为什么第二种写法会引起死锁？",
        "上个例子里若两个事务交换顺序，结果还成立吗？",
    ],
    ids=["embedded-reference", "second-option", "changed-premise"],
)
def test_embedded_references_need_the_previous_turn(follow_up):
    history = (
        ModelMessage("user", "请比较两个事务操作 A、B 两行时的两种加锁顺序。"),
        ModelMessage("assistant", "第一种均先锁 A。第二种分别先锁 A 和 B。"),
    )
    request = ModelRequest((*history, ModelMessage("user", follow_up)))
    assert _auto(request) in {"low", "high"}


def test_tool_protocol_precedes_preserved_depth_and_attached_task():
    request = _attached("请深入分析锁等待图。", "T1 -> T2")
    request = replace(request, preserve_high_effort=True)
    tool = ModelToolDefinition("lock_graph", {"type": "object"})
    assert _auto(replace(request, tools=(tool,))) == "default"
    history = (
        ModelMessage("assistant", tool_calls=(ModelToolCall("lock_graph", {}, "call1"),)),
        ModelMessage("tool", "T2 -> T1", tool_call_id="call1"),
    )
    assert _auto(replace(request, messages=(*history, *request.messages))) == "default"
