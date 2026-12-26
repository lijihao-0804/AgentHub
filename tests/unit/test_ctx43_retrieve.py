from copy import deepcopy

import pytest

from scripts import ctx43_retrieve


def live(events, *, target="Q-73", question="终点在哪里？", limit=5):
    return ctx43_retrieve.retrieve(
        events, target=target, question=question, mode="live", limit=limit
    )


def test_fixed_replays_everything_even_with_zero_optional_limit():
    events = [
        {"id": "e9", "kind": "memory", "text": "前次记录"},
        {"id": "e3", "kind": "source", "text": "另一份资料"},
    ]
    assert ctx43_retrieve.retrieve(events, target="", question="", mode="fixed", limit=0) == (
        events,
        events,
    )


def test_two_hops_prioritize_link_over_question_only_hit_in_chronological_order():
    events = [
        {"id": "e82", "kind": "source", "text": "B15 通往松林。"},
        {"id": "e1", "kind": "memory", "text": "终点在哪里？终点在哪里？"},
        {"id": "e7", "kind": "state", "text": "已受理"},
        {"id": "e6", "kind": "tool", "text": "Ｑ-７３ 对应 b15。"},
        {"id": "e2", "kind": "source", "text": "B150 通往山顶。"},
    ]
    original = deepcopy(events)
    candidates, selected = live(events, limit=2)
    assert candidates == original[:4]
    assert selected == [original[i] for i in (0, 2, 3)]
    assert events == original


def test_rebuild_after_authorization_change_does_not_reuse_index_or_links():
    anchor = {"id": "e6", "kind": "user", "text": "Q-73 使用 T8。"}
    linked = {"id": "e3", "kind": "source", "text": "T8 线路。"}
    assert live([anchor, linked])[1] == [anchor, linked]
    assert live([linked]) == ([], [])
    assert live([anchor]) == ([anchor], [anchor])
    replacement = dict(linked, text="已失效")
    assert live([anchor, replacement]) == ([anchor], [anchor])
    assert live([]) == ([], [])


@pytest.mark.parametrize("limit", [0, 5])
def test_no_hits_keep_only_protected_even_without_optional_slots(limit):
    events = [
        {"id": "e8", "kind": "user", "text": "暂停"},
        {"id": "e5", "kind": "tool", "text": "无关记录"},
        {"id": "e4", "kind": "policy", "text": "规则"},
        {"id": "e7", "kind": "state", "text": "未办理"},
    ]
    required = [events[0], events[2], events[3]]
    assert live(events, limit=limit) == (required, required)


def test_zero_limit_preserves_candidates_and_protected_hits():
    events = [
        {"id": "e1", "kind": "policy", "text": "Q-73"},
        {"id": "e2", "kind": "memory", "text": "Q-73"},
    ]
    assert live(events, limit=0) == (events, events[:1])
    assert live(events, limit=1) == (events, events)


def test_chinese_question_search_uses_bm25_with_newest_tiebreak():
    events = [
        {"id": "e92", "kind": "source", "text": "终点" + "很远" * 20},
        {"id": "e8", "kind": "source", "text": "终点"},
        {"id": "e2", "kind": "source", "text": "终点"},
    ]
    assert live(events, limit=1) == (events, events[-1:])
    assert live(events, limit=2) == (events, events[1:])


def test_no_fallback_to_event_id_prefix_or_query_syntax():
    events = [{"id": "e2", "kind": "source", "text": "Q-730"}]
    assert live(events, question='e2 OR "Q-73"*') == ([], [])
    assert live(events, target="", question="？！") == ([], [])


@pytest.mark.parametrize("limit", [-1, 1.5, True])
def test_invalid_optional_limit(limit):
    with pytest.raises(ValueError):
        live([], limit=limit)


def test_unknown_mode():
    with pytest.raises(ValueError):
        ctx43_retrieve.retrieve([], target="", question="", mode="other")
