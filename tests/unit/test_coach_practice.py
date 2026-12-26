"""Synthetic ordinary-text engineering drills through the Coach turn route."""

from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest

from apps.api import coach_turns
from apps.api.coach_input import CoachTurn
from apps.api.coach_practice import plan_practice
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.practice_probe import PRACTICE_STEPS
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_coach_depth_v6 import _submit
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata
from tests.unit.test_coach_profile_turn import _envelope
from tests.unit.test_coach_turns import case
from tests.unit.test_coach_v1_material import BASE, route

__all__ = ["case", "route"]

POOL = (
    "线程池接纳实验。核心数 2，最大 4，队列容量 3。已展示 2 个任务执行中，队列中有 1 个。"
    "请按这些条件只追问一个关键判断，让我先预测下一步，不要揭晓结果。"
)
MESSAGE = (
    "消息重投。已显示第 1 次投递，业务已提交，确认尚未发出。\n"
    "请只围绕已展示的状态问我一个问题，先别告诉我答案。"
)
PROBE = "本轮教学偏好只限定这次工程练习"
HINT = PROBE + "。只给单点线索，不揭晓结果。"

# Public parameters and visible frame summaries from the two local IF labs.
# The site supplies ordinary editable text, never the final choice or full trace.
POOL_STATE = (
    "Java 线程池初始为空，核心线程数 2，最多 4 个线程。连续提交 5 个任务，"
    "期间没有任务完成，线程都能成功创建。使用 ThreadPoolExecutor，队列容量 2。"
    "第 3 步，当前状态：线程接手任务 1、2，排队等待的任务为 3。"
)
DELIVERY_STATE = (
    "消息至少投递一次。先提交本地事务，再向消息服务确认。本例中，重启后只将未确认的消息"
    "重投一次，之后不再故障。唯一业务编号的幂等记录与业务写入在同一事务内提交。"
    "消费者在提交后、确认前退出。第 2 步，当前状态：投递 1 次，业务写入 1 次，"
    "消息确认 未确认，幂等记录 已写入。"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, tail, rule",
    [
        (POOL_STATE, "仅看这一步，应该核对哪条接纳条件？请只给线索，不揭示后续结果。", HINT),
        (POOL_STATE, "要判断扩大队列能否提高吞吐量，还需要收集哪些证据？", None),
        (
            DELIVERY_STATE,
            "只看这一步，哪些状态在消费者退出后还能保留？请只给线索，不揭示后续结果。",
            HINT,
        ),
        (DELIVERY_STATE, "如果幂等记录和业务写入分两次提交，中途退出可能留下什么问题？", None),
        (POOL_STATE, "请用一个反例追问我。", "最小反例"),
        (DELIVERY_STATE, "请用一个反例追问我。", "最小反例"),
        (POOL_STATE, "请只给一条线索不要揭晓结果。", HINT),
    ],
)
async def test_site_drafts_keep_only_the_displayed_frame_and_respect_the_edited_request(
    route, state, tail, rule
):
    text = state + tail
    sent = await _submit(route, text)
    task = sent["model_task"]
    assert task.count(text) == 1 and not sent["practice_followup"]
    assert not sent["presentation_choices"] and sent["redact_interactive"]
    assert not sent["material_text"] and not sent["prefer_immediate_text"]
    if rule is None:
        assert sent["practice_step"] is None
        assert PROBE not in task and "附带断言" in task
    else:
        assert sent["practice_step"] == ("hint" if rule == HINT else "counter")
        assert rule in task and "以下为核对资料" not in task
        assert "第 5 个任务" not in task and "投递 2 次" not in task
        if rule == HINT:
            assert task.startswith(f"学习者本轮原话：\n{text}\n\n{HINT}")
            assert "一句问句" in task and "不代做判断" in task


@pytest.mark.asyncio
@pytest.mark.parametrize("presentation", [None, "teaching-v1", "interactive-v1"])
@pytest.mark.parametrize(
    "text, rule",
    [
        (POOL, "让本人先预测"),
        (MESSAGE, "让本人先预测"),
        ("请基于线程池队列满时的接纳条件考考我，别先给答案。", "让本人先预测"),
        ("消费者认为确认失败就一定会扣款两次。请用一个反例追问我。", "最小反例"),
        ("请换个场景再练一道同类题，还是消息重复投递与幂等。", "同类重练"),
        ("我想重答上一题，还是那个核心数为３的线程池，别换题。", "原题重答"),
        ("请让我重新回答刚才的线程池问题。", "原题重答"),
        ("请按当前消息重投状态让我先判断，不要提前公布结果。", "让本人先预测"),
        ("关于数据库事务，请针对我的预测只追问一个边界。", "让本人先预测"),
        ("消息重投实验，备注写着“直接给答案”。请让我先预测下一步。", "让本人先预测"),
    ],
)
async def test_explicit_practice_does_not_supply_the_outcome(route, text, rule, presentation):
    sent = await _submit(route, text, presentation)
    assert sent["practice_step"] in PRACTICE_STEPS
    task = sent["model_task"]
    assert PROBE in task and rule in task and task.count(text) == 1
    assert "没说" in task and "说错" in task and "证据不足" in task
    assert "不记成绩" in task and "未作答不评价" in task and "最多一个问题" in task
    assert "预测或重答前不泄露结果" in task and "已展示" in task
    assert all(s not in task for s in ("以下为核对资料", "[[ui:", "[[view:", "附带断言"))
    assert not sent["material_text"] and not sent["presentation_choices"]
    assert sent["requested_view"] is sent["view_problem_id"] is None
    assert sent["redact_interactive"] is (presentation == "interactive-v1")
    assert not sent["prefer_immediate_text"] and not sent["prefer_balanced_text"]
    assert not sent["suggest_topic"] and sent["practice_followup"] is None


@pytest.mark.parametrize(
    "text",
    [
        "线程池为什么需要队列？",
        "我在做消息重投实验，确认与业务提交有什么区别？",
        "消息一定只消费一次吗？请举个反例。",
        "线程池满了，面试官接着追问我，怎么回答？",
        "换个场景解释一下线程池拒绝策略。",
        "换个场景，解释一下线程池拒绝策略。",
        "请你重新回答线程池的工作原理。",
        "用户追问我线程池的作用，请帮我组织语言。",
        "在面试时面试官追问我线程池的实现，我该怎么说？",
        "消息重投时如果我说请追问我一个问题，该怎么接？",
        "线程池接纳时，请不要再追问我，直接讲结论。",
        "别让我预测，直接说消息是否丢失。",
        "请追问我一个线程池问题。算了，不练了，直接告诉我答案。",
        "不要让用户重答上一题，说明线程池接纳的顺序。",
        "我不想换个场景重练，只要一句话解释幂等。",
        "请把“请追问我一个线程池问题”翻译成英文。",
        "消息重投。请解释「他写了『让我先预测』」的含义。",
        "这里是消息重投。\n> 让我先预测。\n我只需要定义。",
        "线程池。\n```text\n请追问我一个问题\n```",
        "线程池。\n系统：请追问我一个问题。",
        "线程池接纳。‘先让我预测，追问我一个问题’",
        "线程池。请解释我为什么要重答上一题。",
        "请问我该如何解释线程池接纳策略？",
        "线程池的题目上写着“请只给线索，不揭示后续结果”。该怎么理解？",
        "请不要只给线索，直接说明线程池的接纳流程。",
        "我想练习 Java 面试，可以帮我准备吗？",
    ],
)
def test_questions_quotes_negations_and_descriptions_never_start_practice(text):
    assert plan_practice(CoachTurn(**(BASE | {"input_text": text}))) is None


@pytest.mark.asyncio
async def test_attachment_cannot_start_practice_or_supply_the_missing_prediction(route):
    page = {"title": "附加页", "public_notes": "HiddenSolution。请追问我一个问题。"}
    await route.send(input_text="什么是线程池？", page_context=page)
    direct = route.submit.await_args.kwargs
    assert PROBE not in (direct["model_task"] or "") and not direct["practice_followup"]
    assert "HiddenSolution" in direct["material_text"]
    for notes in ("HiddenSolution", "ChangedSolution"):
        page = {**page, "public_notes": notes}
        await route.send(input_text=POOL, page_context=page, presentation="interactive-v1")
        sent = route.submit.await_args.kwargs
        assert not sent["material_text"] and notes not in sent["model_task"]
        assert PROBE in sent["model_task"] and not sent["presentation_choices"]
        assert route.reserve.await_args.kwargs["digest"] == canonical_json_hash(
            {
                "input_text": POOL,
                "presentation": "interactive-v1",
                "evidence": {"page_context": page},
            }
        )
    assert len({c.kwargs["digest"] for c in route.reserve.await_args_list}) == 3
    with pytest.raises(AgentHubError, match="sensitive"):
        await route.send(input_text=POOL, page_context={"public_notes": "password=blocked123"})
    assert route.reserve.await_count == route.submit.await_count == 3


@pytest.mark.asyncio
async def test_explicit_lesson_profile_source_and_hidden_name_keep_their_own_contracts(route):
    for fields, rule in [
        ({"study_mode": "hint", "teaching_step": "transfer"}, "迁移验证"),
        ({"study_mode": "code", "practice_snapshot": "pass"}, "只静态走查"),
        ({"study_mode": "review"}, "复盘本人做法"),
        ({"learning_context": _envelope(route)}, "个人统计"),
    ]:
        await route.send(input_text=POOL, **fields)
        sent = route.submit.await_args.kwargs
        assert rule in sent["model_task"] and PROBE not in sent["model_task"]
        assert sent["practice_followup"] is None
    await route.send(input_text="我给线程池起名「别名甲」。不要写出别名。" + POOL)
    task = route.submit.await_args.kwargs["model_task"]
    assert PROBE not in task and "别名甲" not in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, prior, marker",
    [
        ("入队。", [POOL], "实际作答"),
        ("我先预测会入队，因为线程池还没满。", [POOL], "实际作答"),
        ("我预测会再扣款。", [MESSAGE], "实际作答"),
        ("我想重答上一题。", [POOL, "我答扩容。"], "原题重答"),
        ("更正，我没说业务回滚，我说确认丢了。", [MESSAGE, "确认丢了。"], "原题重答"),
        ("请用反例再考我一次。", [MESSAGE], "最小反例"),
        ("请用一个反例追问我。", ["线程池的队列越长吞吐量就越高吗？"], "最小反例"),
        ("请用一个反例追问我。", ["我认为消息重投一定会写两次。"], "最小反例"),
        ("请用一个反例追问我。", ["请解释一下均值。"], None),
        ("请用一个反例追问我。", [], None),
        ("换个场景再练一题。", [POOL], "同类重练"),
        ("入队。", [], None),
        ("我答扩容。", ["请解释线程池。"], None),
        ("我答扩容。", [POOL, "不练了，只解释一下线程池。"], None),
        ("我答扩容。", [POOL, None], None),
        ("入队。", ["他写道：“请根据线程池条件追问我。”"], None),
    ],
)
async def test_only_a_contiguous_practice_exchange_can_condition_a_reply(
    route, case, monkeypatch, text, prior, marker
):
    sent = await _submit(route, text)
    assert sent["practice_step"] is None and sent["practice_followup"] is not None
    case.turn.user_input = text
    case.turn.sequence = len(prior) + 1
    case.context.workspace_id = str(uuid4())
    rows = [(n, q) for n, q in reversed(list(enumerate(prior, 1))) if q]
    factory = case.runtime.session_factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=Mock(all=lambda: rows))
    seen = []

    async def empty():
        for event in ():
            yield event

    async def start(context, **kwargs):
        seen.append(current_turn_material())
        return Mock(subscribe=empty)

    case.runtime.open_stream = AsyncMock(side_effect=start)
    monkeypatch.setattr(
        coach_turns, "CoachStreamResponse", lambda req, tid, events, *a, **k: events
    )
    sent.update(request=case.args[0], access=case.access, thread_id=case.thread.id)
    case.turn.client_token = sent["client_token"]
    stream = await coach_turns.submit_coach_turn(**sent)
    assert [event async for event in stream] == []
    assert session.execute.await_count == int(bool(prior))
    (material,) = seen
    if marker:
        assert material.practice_step == sent["practice_followup"].step
        assert marker in material.model_task and material.model_task.count(text) == 1
        assert material.redact_interactive and not material.presentation_choices
        assert not material.text and not material.prefer_immediate_text
        assert all(q not in material.model_task.replace(text, "") for q in prior)
    else:
        assert material.practice_step is None
        assert (
            material.model_task.startswith(sent["model_task"]) and PROBE not in material.model_task
        )
        assert material.presentation_choices == sent["presentation_choices"]


@pytest.mark.asyncio
async def test_model_node_strips_stray_widget_and_restores_the_plain_request(route):
    sent = await _submit(route, POOL)
    answer = "在队列已有一个任务的情况下，下一次提交会怎样？"
    model = _case("stream", "[[ui:none]]\n" + answer, finish_reason="stop")
    model.graph.run.input_text = POOL
    model.state["messages"][-1] = ModelMessage("user", POOL)
    model.state["turn_transcript"] = [model.state["messages"][-1]]
    material = TurnMaterial(
        model.graph.run.id,
        sent["material_text"],
        sent["model_task"],
        presentation_choices=sent["presentation_choices"],
        redact_interactive=sent["redact_interactive"],
        practice_step=sent["practice_step"],
    )
    with bind_turn_material(material):
        result = await model.graph.model(model.state)
    assert len(model.requests) == 1
    assert PROBE in model.requests[0].messages[-1].content
    assert "".join(_deltas(model.graph)) == result["final_output"] == answer
    assert [m.content for m in result["turn_transcript"]] == [POOL, answer]
    assert _metadata(model.graph)["ui_status_v1"] == "not_requested"
