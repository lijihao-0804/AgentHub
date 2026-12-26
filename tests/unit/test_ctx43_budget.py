import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.model_gateway.contracts import ModelMessage
from scripts import ctx43_budget


def test_exact_fit_matches_runtime_policy_and_only_logs_counts():
    messages = [
        {"role": "system", "content": "  只读核对  "},
        {"role": "user", "content": "先前批准 order-private-123"},
        {"role": "assistant", "content": "已记录。"},
        {"role": "user", "content": "撤回批准。\n现在可执行吗？"},
    ]
    original = deepcopy(messages)
    expected = (
        ContextBudgetPolicy(
            profiles=[SimpleNamespace(max_context_tokens=4096, max_tokens=32)],
            config=ContextBudgetConfig(reserved_output_tokens=32),
        )
        .admit(
            [ModelMessage(**message) for message in messages],
            categories=[
                ContextCategory.SYSTEM_PROMPT,
                ContextCategory.CONVERSATION,
                ContextCategory.CONVERSATION,
                ContextCategory.CURRENT_USER_TASK,
            ],
        )
        .usage
    )
    total = ctx43_budget.estimate(messages)
    assert total == expected.estimated_input_before
    admitted, budget = ctx43_budget.admit(messages, window=total + 32, reserve=32)
    assert admitted is messages
    assert messages == original
    assert json.loads(json.dumps(budget)) == {
        "window": total + 32,
        "reserve": 32,
        "available_input": total,
        "estimated": total,
        "by_category": {k.value: v for k, v in expected.estimated_by_category.items()},
    }
    assert sum(budget["by_category"].values()) == total


@pytest.mark.parametrize("role", ["system", "assistant", "user"])
def test_one_token_short_rejects_instead_of_dropping_history(role):
    messages = [
        {"role": role, "content": "private-history" * 20},
        {"role": "assistant", "content": "OK"},
        {"role": "user", "content": "继续"},
    ]
    original = deepcopy(messages)
    with pytest.raises(ValueError, match="budget exceeded") as error:
        ctx43_budget.admit(messages, window=ctx43_budget.estimate(messages) + 7, reserve=8)
    assert "private-history" not in str(error.value)
    assert messages == original


def test_rejects_same_size_policy_rewrite(monkeypatch):
    real_admit = ContextBudgetPolicy.admit

    def rewrite(*args, **kwargs):
        result = real_admit(*args, **kwargs)
        return replace(result, messages=(ModelMessage(role="user", content="yes"),))

    monkeypatch.setattr(ContextBudgetPolicy, "admit", rewrite)
    with pytest.raises(ValueError, match="complete input"):
        ctx43_budget.admit([{"role": "user", "content": "no!"}], window=10, reserve=0)


def test_empty_preselection_and_no_reserve():
    assert ctx43_budget.estimate([]) == 0
    assert ctx43_budget.admit([], window=1, reserve=0)[1]["estimated"] == 0


@pytest.mark.parametrize(
    ("window", "reserve"), [(0, 0), (4, 4), (5, 6), (5, -1), (True, 0), (5, False), (5.5, 1)]
)
def test_rejects_invalid_budget(window, reserve):
    with pytest.raises(ValueError):
        ctx43_budget.admit([], window=window, reserve=reserve)


@pytest.mark.parametrize(
    "item",
    [
        {"role": "user"},
        {"role": "assistant", "content": None},
        {"role": "tool", "content": "orphan"},
        {"role": "unknown", "content": "text"},
        {"role": "user", "content": "text", "name": "uncounted"},
    ],
)
def test_estimation_and_admission_reject_the_same_invalid_shapes(item):
    with pytest.raises(ValueError):
        ctx43_budget.estimate([item])
    with pytest.raises(ValueError):
        ctx43_budget.admit([item], window=100, reserve=0)
