"""Exercise the actual task sent to the Coach submit boundary, offline."""

import pytest

from apps.api.coach_presentation import _ACCURACY
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "presentation", "fast", "views"),
    [
        ("什么是事务？", "interactive-v1", True, False),
        ("简单解释一下缓存的作用。", None, True, False),
        ("为什么服务器需要限制并发？", "interactive-v1", True, False),
        ("请只用一句话解释什么是多态。", "teaching-v1", True, False),
        ("只用文字解释一下 LRU，不要动画。", "interactive-v1", True, False),
        ("解释一下水位线与事件时间的区别。", "interactive-v1", False, False),
        ("我改了导出规则，先前已导出的文件会跟着变吗？", "interactive-v1", False, True),
        (
            "两台仪表都显示十五，分别有正负一的误差，实际读数最多相差多少？",
            "interactive-v1",
            False,
            True,
        ),
        ("确认订单之后，物流单就一定已经创建了吗", "interactive-v1", False, True),
        ("Can both statements be true?", "interactive-v1", False, True),
        ("什么是偏序关系？", "teaching-v1", False, True),
        ("详细解释事务的优缺点。", "interactive-v1", False, False),
        ("只用一句话解释此推论并给出反例。", "interactive-v1", False, False),
    ],
)
async def test_check_follows_task_without_choosing_budget_or_view(
    route, text, presentation, fast, views
):
    fields = {"presentation": presentation} if presentation else {}
    await route.send(input_text=text, **fields)
    route.submit.assert_awaited_once()
    sent = route.submit.await_args.kwargs
    task = sent["model_task"]
    assert task.count(text) == task.count(_ACCURACY) == 1
    assert sent["input_text"] == text and not sent["material_text"]
    assert sent["prefer_immediate_text"] is fast
    assert bool(sent["presentation_choices"]) is views
    assert sent["redact_interactive"] is (presentation == "interactive-v1" and not views)
    if not views:
        instructions, marker, reference = task.partition("\n以下为核对资料")
        facts, control, suffix = reference.partition("\n本轮仅用正文作答")
        assert len(instructions + control + suffix) - len(text) <= 220
        assert len(marker + facts) <= 240
        if "LRU" in text:
            assert "最久未访问" in facts
    if presentation == "teaching-v1" and "一句话" in text:
        assert "结束标点" in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"input_text": "你好", "presentation": "interactive-v1"},
        {"input_text": "用动画解释缓存淘汰", "presentation": "interactive-v1"},
        {
            "input_text": "解释一下水位线与事件时间的区别，用表格对比。",
            "presentation": "interactive-v1",
        },
        {"input_text": "能用动画演示一下吗？", "presentation": "interactive-v1"},
        {"presentation": "interactive-v1", "page_context": {"problem_id": 1}},
        {"study_mode": "hint", "teaching_step": "demo", "presentation": "teaching-v1"},
        {"study_mode": "review"},
        {"study_mode": "code", "practice_snapshot": "value = 5", "presentation": "code-v1"},
    ],
)
async def test_specialized_tasks_stay_separate(route, fields):
    await route.send(**({"input_text": "解释一下事务。"} | fields))
    sent = route.submit.await_args.kwargs
    assert _ACCURACY not in (sent["model_task"] or "")
    if fields.get("presentation") == "interactive-v1" and fields.get("input_text") != "你好":
        assert sent["presentation_choices"] == ("interactive_v1",)


@pytest.mark.asyncio
async def test_signed_facts_keep_their_own_evidence_rules(route):
    facts = {"progress": {"problem_id": 1, "rounds": 1, "submits": 1, "ac_submits": 1}}
    grant = _signed(route.scope, facts=facts).model_dump(exclude_none=True)
    await route.send(input_text="解释一下我的进度。", learning_context=grant)
    sent = route.submit.await_args.kwargs
    assert "learning_facts" in sent["model_task"] and _ACCURACY not in sent["model_task"]
    assert not sent["prefer_immediate_text"]
