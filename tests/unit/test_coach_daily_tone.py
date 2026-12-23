"""Check the actual, ephemeral Coach instructions without calling a model."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import (
    _ACCURACY,
    _BRIEF,
    _DETAIL,
    concise_reply,
    plan_presentation,
    requires_deep_answer,
)
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


def _turn(text, **fields):
    return CoachTurn(
        input_text=text, client_token="a" * 32, presentation="interactive-v1", **fields
    )


async def _plain(route, text):
    await route.send(input_text=text, presentation="interactive-v1")
    route.submit.assert_awaited_once()
    sent = route.submit.await_args.kwargs
    assert sent["input_text"] == text and not sent["material_text"]
    assert sent["redact_interactive"] and not sent["presentation_choices"]
    assert sent["requested_view"] is sent["view_problem_id"] is None
    task = sent["model_task"]
    assert task.count(text) == 1 and "不复述提示" in task
    assert "[[ui:" not in task and "show_animation" not in task
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "讲座原长80分钟，播放器以2倍速播放，所用时间怎么变？",
        "同样的货物由每分钟4件变成每分钟8件，时间会变长还是变短，如何判断？",
    ],
)
async def test_change_in_rate_is_a_textual_problem(route, text):
    task = await _plain(route, text)
    assert "明确不变量" in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "style"),
    [
        ("只有半小时，附近没有公园，有什么放松的建议？只给两项。", "具体可行"),
        ("今天特别累，想找人聊聊，别给我建议。", "只在对方想听时给建议"),
        ("I just need to vent. No advice, please.", "只在对方想听时给建议"),
        ("帮我写条短信，告诉朋友我只想找人聊聊。", "能用的原话"),
        ("朋友不吃辣，帮我安排一顿简单的晚餐，别用烤箱。", "具体可行"),
        ("请推荐三种不用买材料的亲子活动，每种一行。", "具体可行"),
        ("Can you suggest two low-cost ideas for a rainy afternoon?", "具体可行"),
        ("想找点事放松一下，给我两个建议，只要活动名。", "具体可行"),
        ("怎么委婉拒绝临时邀请，又让对方知道下次还想去？", "语气自然"),
        ("怎么回答朋友发来的这条消息比较自然？“你周日有空吗？”", "语气自然"),
        ("帮我写一封邮件，礼貌地请求同事改期。别替我定时间。", "语气自然"),
        ("请把“今天来不了”改成一句委婉的回复。", "语气自然"),
        ("Rewrite this invitation in a warmer tone. Keep the date.", "语气自然"),
        (
            "朋友说：“这次面试又没过，不想出门了。”我想安慰他一下，"
            "顺便约他喝杯茶，替我回两句，像熟人聊天。",
            "语气自然",
        ),
        (
            "同学发来「刚才演示的时候没讲好，我好难过」。\n\n"
            "帮我回复她，先表示理解，再问她愿不愿意聊聊。不用感叹号。",
            "语气自然",
        ),
    ],
)
async def test_everyday_deliverable_preserves_the_whole_request(route, text, style):
    task = await _plain(route, text)
    assert style in task and "保留全部限制" in task and "内容、口吻、篇幅和格式" in task
    assert len(task) - len(text) <= 110
    for rule in ("必要条件", "规范与实现", "适用边界", "反例检验", "以下为核对资料"):
        assert rule not in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, check",
    [
        ("为什么一次网络故障不足以确认根因？", "区分已知与猜测"),
        ("应用迁移时怎么安排回滚顺序？", "各步前提"),
        ("怎么回复室友的消息，告诉她快递到了？", "分清说话人"),
        ("他邀我出门，替我回个轻松的微信，说我正在忙。", "分清说话人"),
        ("任务依次收到三次通知，其中一次重复，每次返回什么结果？", "当时的有效值"),
        ("换了分流算法，怎么验证观察到的提升来自算法而非流量变化？", "固定对照条件"),
    ],
)
async def test_task_specific_evidence_checks(route, text, check):
    await route.send(input_text=text, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert text in task and check in task
    if "分清说话人" in check:
        assert "区分已知与猜测" not in task


@pytest.mark.asyncio
@pytest.mark.parametrize("presentation", [None, "teaching-v1"])
async def test_draft_is_also_plain_when_interactive_v1_is_absent(route, presentation):
    text = "替我回两句，先说收到，再约明天聊。"
    fields = {"presentation": presentation} if presentation else {}
    await route.send(input_text=text, **fields)
    sent = route.submit.await_args.kwargs
    assert not sent["presentation_choices"]
    assert "语气自然" in sent["model_task"] and text in sent["model_task"]


@pytest.mark.asyncio
async def test_explicit_one_sentence_keeps_legacy_length_rule(route):
    text = "只用一句话帮我写一条道谢短信。"
    await route.send(input_text=text, presentation="teaching-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert task.count(text) == 1 and "语气自然" in task and "结束标点" in task
    assert "充分条件" not in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "为什么天空是蓝色的？",
        "什么是光合作用？",
        "讲讲缓存的作用，举个例子。",
        "请解释自动重试的机制。",
        "有人问“给我一点建议”，这句话是什么意思？",
        "请推荐一个存储方案，要求高并发。",
        "为什么播放器需要缓存？",
        "提高播放速度后声音为什么可能变尖？",
        "音频原采样率为 32 kHz，按 48 kHz 播放，为什么音调变高？",
        "播放器把一段录音按两倍速播放，声音为什么会变高？",
    ],
)
async def test_explanation_keeps_checks_without_forcing_formal_distinctions(route, text):
    task = await _plain(route, text)
    assert task.count(_ACCURACY) == 1 and len(task) - len(text) <= 220
    assert "充分条件" not in task and "规范与实现" not in task
    assert "反例检验" not in task
    assert "语气自然" not in task and "具体可行" not in task


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("什么是充分条件？", "必要条件与充分条件"),
        ("请解释协议要求和具体实现的区别。", "规范与实现"),
        ("只用一句话解释为什么数据库要有索引。", _BRIEF),
        ("每天最多能借三本，12天最多多少本？给我建议。", "整数可行性"),
        ("请详细说明理由，给我一些建议。", _DETAIL),
    ],
)
def test_accuracy_and_explicit_depth_still_follow_the_question(text, rule):
    turn = _turn(text)
    task = concise_reply(turn)
    assert _ACCURACY in task and rule in task
    if rule == _DETAIL:
        assert requires_deep_answer(turn)


@pytest.mark.parametrize(
    "text",
    [
        "替我写一段通知，并用表格列出日期。",
        "帮我写一段介绍，用动\u200b画解释。",
        "给我一些建议，演示第146题。",
        "帮我改写上一步的例子。",
        "给我推荐一组数据演示两数之和。",
        "播放器里演示本题。",
        "为什么播放器卡住了？播放原题动画。",
        "请按两倍速播放，为什么音调变了？",
        "为什么播放速度变了，按原速播放。",
        "按两倍速播放，为什么听不清？",
        "为什么播放器有延迟？请用图解说明。",
        "刚才的播放器为什么会暂停？",
        "播放速度为什么不一样？给我举个例子。",
    ],
)
def test_explicit_visual_exercise_example_or_ambiguous_playback_keeps_planning(text):
    plan = plan_presentation(_turn(text))
    assert plan is not None and plan.choices == ("interactive_v1",)


@pytest.mark.parametrize(
    "text",
    ["为什么播放器有延迟？", "帮我写一条留言。", "给我几个建议。"],
)
def test_page_is_not_standalone_prose(text):
    turn = _turn(text, page_context={"problem_id": 146})
    plan = plan_presentation(turn)
    assert plan is not None and plan.view_problem_id == 146


@pytest.mark.parametrize(
    "text",
    [
        "怎么说明并发控制中的取舍？",
        "怎么回滚刚执行的更改？",
        "帮我写一条查找重复值的 SQL。",
        "帮我写一段正则匹配日期。",
        "Write a function to reverse words.",
        "读完“帮我写一封邮件”，请解释这句话是什么意思。",
        "为什么要改写查询条件？",
    ],
)
def test_prose_cues_alone_cannot_turn_a_technical_request_into_a_draft(text):
    turn = _turn(text)
    plan = plan_presentation(turn)
    task = plan.model_task if plan else concise_reply(turn)
    assert task and "语气自然" not in task


@pytest.mark.asyncio
async def test_learning_grant_keeps_the_evidence_boundary(route):
    facts = {"progress": {"problem_id": 1, "rounds": 1, "submits": 1, "ac_submits": 1}}
    grant = _signed(route.scope, facts=facts).model_dump(exclude_none=True)
    await route.send(input_text="根据我的进度给我几条建议。", learning_context=grant)
    task = route.submit.await_args.kwargs["model_task"]
    assert "learning_facts" in task and "具体可行" not in task


@pytest.mark.asyncio
async def test_code_is_not_creative_writing(route):
    await route.send(
        input_text="帮我改写这段程序，给我一点建议。",
        study_mode="code",
        presentation="code-v1",
        practice_snapshot="print(2 + 3)",
    )
    task = route.submit.await_args.kwargs["model_task"]
    assert "静态走查、未运行" in task and "语气自然" not in task
