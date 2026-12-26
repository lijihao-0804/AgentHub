from copy import deepcopy

import pytest

from packages.agent_runtime.context_budget import ContextBudgetPolicy
from scripts import ctx43_baselines, ctx43_budget

SYSTEM = "仅依据可见材料作答。"
QUESTION = "当前可以执行吗？"
RESERVE = 19


def history():
    return [
        {"id": "e9", "kind": "source", "text": "旧资料"},
        {"id": "e88", "kind": "policy", "text": "必须核验授权。"},
        {"id": "e31", "kind": "tool", "text": "旧观察" * 40},
        {"id": "e6", "kind": "user", "text": " 撤回。\n"},
        {"id": "e2", "kind": "memory", "text": "以前的偏好"},
        {"id": "e1", "kind": "tool", "text": "新观察"},
        {"id": "e7", "kind": "state", "text": "尚未执行。"},
    ]


def window_for(events):
    messages = [
        {"role": "system", "content": SYSTEM},
        *({"role": "user", "content": ctx43_baselines.line(item)} for item in events),
        {"role": "user", "content": QUESTION},
    ]
    return ctx43_budget.estimate(messages) + RESERVE


def runtime(events, window):
    return ctx43_baselines.runtime_events(
        events, system=SYSTEM, question=QUESTION, window=window, reserve=RESERVE
    )


def test_line_preserves_whitespace_and_id():
    assert ctx43_baselines.line(history()[3]) == "[e6|user]  撤回。\n"


@pytest.mark.parametrize("strategy", ["full", "tail", "mask"])
def test_no_unnecessary_drops_or_edits(strategy):
    events = history()
    expected = deepcopy(events)
    assert ctx43_baselines.baseline(events, strategy=strategy, fits=lambda _: True) == expected
    assert events == expected


@pytest.mark.parametrize(
    ("strategy", "limit", "indices"),
    [
        ("tail", 5, [1, 3, 4, 5, 6]),
        ("tail", 3, [1, 3, 6]),
        ("mask", 6, [0, 1, 3, 4, 5, 6]),
        ("mask", 5, [0, 1, 3, 4, 6]),
    ],
)
def test_drop_only_eligible_whole_events_in_time_order(strategy, limit, indices):
    events = history()
    original = deepcopy(events)
    actual = ctx43_baselines.baseline(events, strategy=strategy, fits=lambda xs: len(xs) <= limit)
    assert actual == [original[i] for i in indices]
    assert events == original


@pytest.mark.parametrize(("strategy", "limit"), [("full", 6), ("tail", 2), ("mask", 4)])
def test_no_silent_fallback_on_overflow(strategy, limit):
    events = history()
    original = deepcopy(events)
    with pytest.raises(ValueError):
        ctx43_baselines.baseline(events, strategy=strategy, fits=lambda xs: len(xs) <= limit)
    assert events == original


def test_unknown_strategy_rejected_even_when_full_fits():
    with pytest.raises(ValueError):
        ctx43_baselines.baseline([], strategy="other", fits=lambda _: True)


def test_runtime_uses_real_policy_and_keeps_newest_suffix(monkeypatch):
    events = history()
    original = deepcopy(events)
    # Small e9 would fit, but retaining it would skip the larger, newer e31.
    window = window_for([events[i] for i in (0, 1, 3, 4, 5, 6)])
    real_admit = ContextBudgetPolicy.admit
    calls = []

    def observed(policy, messages, *args, **kwargs):
        calls.append([(message.role, message.content) for message in messages])
        return real_admit(policy, messages, *args, **kwargs)

    monkeypatch.setattr(ContextBudgetPolicy, "admit", observed)
    assert runtime(events, window) == [original[i] for i in (1, 3, 4, 5, 6)]
    assert calls == [
        [
            ("system", SYSTEM),
            *(("user", ctx43_baselines.line(event)) for event in original),
            ("user", QUESTION),
        ]
    ]
    assert events == original


def test_runtime_requires_newest_optional_exchange_and_charges_protected_events():
    events = history()
    smallest = [events[i] for i in (1, 3, 5, 6)]
    exact = window_for(smallest)
    assert runtime(events, exact) == smallest
    with pytest.raises(ValueError):
        runtime(events, exact - 1)


@pytest.mark.parametrize("indices", [[], [1, 3, 6], list(range(7))])
def test_runtime_exact_fit_including_fixed_messages(indices):
    events = [history()[i] for i in indices]
    exact = window_for(events)
    assert runtime(events, exact) == events
    if len(indices) <= 3:
        with pytest.raises(ValueError):
            runtime(events, exact - 1)
