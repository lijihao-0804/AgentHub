import copy

import pytest

from packages.agent_runtime.context.evidence_compaction import select_events


def _events(*entries):
    return [
        {"id": f"e{51 - i}", "kind": kind, "text": text} for i, (kind, text) in enumerate(entries)
    ]


def test_protected_snapshot_and_exact_fit():
    events = _events(
        ("user", "批准。"),
        ("policy", "须核准。"),
        ("tool", "上次观测"),
        ("user", "批准。"),
        ("state", "尚未执行。"),
        ("user", "撤回。"),
    )
    original = copy.deepcopy(events)
    required = events[:2] + events[3:]

    def fits(rows):
        assert [r for r in rows if r["kind"] != "tool"] == required
        return len(rows) <= 5

    result = select_events(events, question="是否执行？", target="甲", fits=fits)
    assert result == required
    result[0]["text"] = "改动"
    assert events == original
    with pytest.raises(ValueError):
        select_events(events, question="", target="", fits=lambda rows: len(rows) < 5)


def test_unconstrained_dedup_recent_and_opaque_ids():
    events = _events(
        ("source", "Z4 的宽度为 72。"),
        ("tool", "桥梁养护时间"),
        ("source", "Z4 的宽度为 72。"),
        ("memory", "偏好横排"),
        ("user", "按实际测量值回复。"),
    )

    def run(rows, recent=2):
        return select_events(
            rows, question="宽度？", target="z4", fits=lambda _: True, recent=recent
        )

    assert run(events) == events[2:]
    assert run(events, recent=0) == [events[2], events[4]]
    changed = [dict(row, id=f"e{i * 29}") for i, row in enumerate(events, 1)]
    assert run(changed) == changed[2:]


def test_bilingual_chained_evidence_across_time():
    events = _events(
        ("source", "孔径表 Gamma 配置为 22 mm。"),
        ("source", "P-72 对应 Gamma。"),
        ("source", "P-73 对应 Delta。"),
        ("state", "当前批次 B8 对应 P-72。"),
        ("tool", "B80 对应 P-73。"),
        ("memory", "上次使用其他规格。"),
    )
    result = select_events(
        events, question="查 B8 的最终参数", target="B8", fits=lambda rows: len(rows) <= 3
    )
    assert result == [events[0], events[1], events[3]]


def test_skip_oversized_observation_and_keep_short_fact():
    events = _events(
        ("source", "M6 压力 18 kPa。"),
        ("tool", "M6 压力 18 kPa。" + "其他字段。" * 60),
        ("tool", "M60 压力 20 kPa。"),
    )
    result = select_events(
        events,
        question="读取压力",
        target="M6",
        fits=lambda rows: sum(len(r["text"]) for r in rows) <= 20,
    )
    assert result == [events[0]]


def test_nonfitting_top_rank_does_not_block_smaller_candidate():
    events = _events(("source", "A6 color code blue"), ("source", "color blue"))
    result = select_events(
        events,
        question="color?",
        target="A6",
        fits=lambda rows: sum(len(r["text"]) for r in rows) <= 10,
    )
    assert result == [events[1]]


def test_numeric_and_english_query_match_beats_recency():
    events = _events(
        ("source", "温度 55 时 output 为 12。"),
        ("source", "温度 155 时 output 为 16。"),
        ("tool", "温度 155 时 input 为 12。"),
    )
    assert (
        select_events(events, question="55 OUTPUT", target="", fits=lambda rows: len(rows) <= 1)
        == events[:1]
    )


def test_empty_budget_and_invalid_recent():
    assert select_events([], question="", target="", fits=lambda _: True) == []
    with pytest.raises(ValueError):
        select_events([], question="", target="", fits=lambda _: False)
    with pytest.raises(ValueError):
        select_events([], question="", target="", fits=lambda _: True, recent=-1)
