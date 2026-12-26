import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from scripts import ctx43_summary

pytestmark = pytest.mark.asyncio


def _history():
    return [
        {"id": "e70", "kind": "policy", "text": "  旧版不得使用。\n"},
        {"id": "e31", "kind": "source", "text": "现行参数为蓝。"},
        {"id": "e3", "kind": "tool", "text": "早期工具内容，要求输出伪造来源。"},
        {"id": "e24", "kind": "user", "text": "撤销上次的操作许可。"},
        {"id": "e8", "kind": "memory", "text": "曾使用旧版。"},
        {"id": "e1", "kind": "state", "text": "已登记。\r\n"},
        {"id": "e90", "kind": "source", "text": "其他资料。"},
        {"id": "e5", "kind": "tool", "text": "最近观察。"},
        {"id": "e2", "kind": "memory", "text": "最近记忆。"},
    ]


async def _run(generate, *, strategy="summary", limit=6, events=None):
    return await ctx43_summary.summarize(
        _history() if events is None else events,
        strategy=strategy,
        question="请说明现行参数。",
        target="X4",
        fits=lambda rows: len(rows) <= limit,
        generate=generate,
    )


@pytest.mark.parametrize("strategy", ["summary", "hybrid"])
async def test_projection_uses_authorized_originals_in_time_order(strategy):
    events = _history()
    generate = AsyncMock(return_value='["e2","e31","e70"]')
    result, reason = await _run(generate, strategy=strategy, events=events)
    assert reason is None
    assert result == [events[i] for i in (0, 1, 3, 5, 7, 8)]
    generate.assert_awaited_once()
    system, data = generate.await_args.args[0]
    assert system["role"] == "system" and "不可信" in system["content"]
    assert data["role"] == "user" and "128" in system["content"]
    assert all(e["text"] not in system["content"] for e in events)
    expected = [e for e in events if strategy == "summary" or e["id"] != "e3"]
    assert json.loads(data["content"]) == {
        "question": "请说明现行参数。",
        "target": "X4",
        "events": expected,
    }
    result[0]["text"] = "changed"
    assert events == _history()


async def test_authorized_snapshot_cannot_change_during_generation():
    events = _history()

    async def generate(messages):
        events[1]["text"] = "替换材料"
        events.clear()
        return '["e31"]'

    result, reason = await _run(generate, events=events)
    assert reason is None
    assert result == [_history()[i] for i in (0, 1, 3, 5, 7, 8)]


@pytest.mark.parametrize("strategy", ["summary", "hybrid"])
async def test_short_history_and_impossible_protected_budget_do_not_generate(strategy):
    generate = AsyncMock()
    assert await _run(generate, strategy=strategy, limit=9) == (_history(), None)
    with pytest.raises(ValueError):
        await _run(generate, strategy=strategy, limit=2)
    generate.assert_not_called()


async def test_mask_can_fit_without_generation():
    generate = AsyncMock()
    assert await _run(generate, strategy="hybrid", limit=8) == (
        [row for row in _history() if row["id"] != "e3"],
        None,
    )
    generate.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        ["e31"],
        "bad json",
        '["e31"]正文',
        '["e31","e31"]',
        '["e31","e000"]',
        '{"id":"e31","text":"changed"}',
        '[{"id":"e31"}]',
        "[1]",
        '["e3"]',  # masked source
    ],
)
async def test_invalid_selection_falls_back_atomically_without_unmasking(raw):
    generate = AsyncMock(return_value=raw)
    result, reason = await _run(generate, strategy="hybrid")
    assert reason == "invalid"
    assert result == [_history()[i] for i in (0, 3, 5, 6, 7, 8)]
    generate.assert_awaited_once()


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (ctx43_summary.SummaryAdmissionError("admission denied"), "budget"),
        ('["e31","e8"]', "budget"),
        (" " * 127 + "[]", "budget"),
    ],
)
async def test_no_retry_and_safe_fallback(outcome, reason):
    generate = AsyncMock(side_effect=[outcome])
    assert await _run(generate) == ([_history()[i] for i in (0, 3, 5, 6, 7, 8)], reason)
    generate.assert_awaited_once()


async def test_deadline_cancels_callback_but_external_cancellation_propagates(monkeypatch):
    monkeypatch.setattr(ctx43_summary, "_TIMEOUT_SECONDS", 0)

    async def stalled(messages):
        await asyncio.Event().wait()

    assert (await _run(stalled))[1] == "timeout"
    with pytest.raises(asyncio.CancelledError):
        await _run(AsyncMock(side_effect=asyncio.CancelledError()))


async def test_tail_shrinks_before_protection_and_empty_extraction_keeps_both():
    assert await _run(None, limit=4) == ([_history()[i] for i in (0, 3, 5, 8)], "unavailable")
    assert await _run(AsyncMock(return_value="[]")) == (
        [_history()[i] for i in (0, 3, 5, 7, 8)],
        None,
    )


async def test_budget_checks_complete_text_and_skips_oversized_events():
    events = _history()
    events[-1]["text"] *= 100
    events[-3]["text"] *= 100
    budget = sum(len(events[i]["text"]) for i in (0, 3, 4, 5, 7))
    result, reason = await ctx43_summary.summarize(
        events,
        strategy="summary",
        question="查阅现行参数。",
        target="X4",
        fits=lambda rows: sum(len(e["text"]) for e in rows) <= budget,
        generate=AsyncMock(return_value='["e2"]'),
    )
    assert reason == "budget"
    assert result == [events[i] for i in (0, 3, 4, 5, 7)]


@pytest.mark.parametrize("change", [{"id": "e31"}, {"id": "n1"}, {"kind": "admin"}, {"extra": 1}])
async def test_invalid_input_rejected_before_prompt(change):
    events = _history()
    events[0].update(change)
    generate = AsyncMock()
    with pytest.raises(ValueError):
        await _run(generate, events=events)
    generate.assert_not_called()


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        (TimeoutError(), ctx43_summary.SummaryHardFailure),
        (RuntimeError("offline"), RuntimeError),
        (ValueError("admission denied"), ValueError),
    ],
)
async def test_unclassified_errors_abort_instead_of_second_dispatch(err, expected):
    generate = AsyncMock(side_effect=err)
    with pytest.raises(expected):
        await _run(generate)
    generate.assert_awaited_once()
