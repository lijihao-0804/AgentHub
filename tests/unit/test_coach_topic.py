"""A session topic uses only the original public question and the first answer."""

from unittest.mock import AsyncMock, Mock

import pytest

from apps.api import coach_turns
from packages.agent_runtime.turn_material import current_turn_material
from tests.unit.test_coach_turns import case
from tests.unit.test_coach_v1_material import route

__all__ = ["case", "route"]


@pytest.mark.asyncio
@pytest.mark.parametrize("visual", [False, True])
@pytest.mark.parametrize(
    ("extra", "allowed"),
    [
        ({}, True),
        ({"page_context": {"title": "章节"}}, False),
        ({"study_mode": "hint", "teaching_step": "demo"}, False),
        ({"presentation": "teaching-v1"}, False),
    ],
)
async def test_route_topic_scope(route, extra, allowed, visual):
    text = "请解释一下缓存淘汰策略" + ("，用表格对比。" if visual else "")
    fields = {"presentation": "interactive-v1", "input_text": text, **extra}
    await route.send(**fields)
    sent = route.submit.await_args.kwargs
    assert sent["input_text"] == text
    assert sent["suggest_topic"] is (allowed and visual)
    if not extra:
        # The heading instruction belongs to a negotiated interactive task only.
        assert sent["presentation_choices"] == (("interactive_v1",) if visual else ())
        assert sent["redact_interactive"] is not visual


@pytest.mark.asyncio
async def test_no_topic_for_attachments_or_unnegotiated_requests(route):
    await route.send(page_context={"title": "章节", "selected_text": "不作标题"})
    assert not route.submit.await_args.kwargs["suggest_topic"]
    await route.send(input_text="普通问题")
    assert not route.submit.await_args.kwargs["suggest_topic"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sequence", "allowed"), [(1, True), (2, False)])
async def test_topic_only_reaches_first_model_request(case, monkeypatch, sequence, allowed):
    case.turn.sequence = sequence
    seen = []

    async def empty():
        for event in ():
            yield event

    async def start(context, **kwargs):
        assert kwargs["input_text"] == "question"
        seen.append(current_turn_material())
        return hub

    hub = Mock(subscribe=empty)
    case.runtime.open_stream = AsyncMock(side_effect=start)
    monkeypatch.setattr(
        coach_turns, "CoachStreamResponse", lambda req, tid, events, *a, **k: events
    )
    stream = await coach_turns.submit_coach_turn(
        *case.args,
        model_task="原有视图指令",
        presentation_choices=("interactive_v1",),
        suggest_topic=True,
    )
    assert [event async for event in stream] == []
    assert len(seen) == 1 and current_turn_material() is None
    assert seen[0].model_task.startswith("原有视图指令")
    assert ("二级标题" in seen[0].model_task) is allowed


@pytest.mark.parametrize(
    "text", ["只回答 17", "用一句话讲解", "JSON only", "我的密码 123456", "写代码"]
)
def test_strict_answers_keep_existing_task(text):
    assert coach_turns._first_topic("原指令", text) == "原指令"
