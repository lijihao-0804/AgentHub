"""All-or-nothing admission for preselected CTX43 text messages."""

import sys
from types import SimpleNamespace

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextBudgetUsage,
    ContextCategory,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage


def _usage(messages: list[dict], *, window: int, reserve: int) -> ContextBudgetUsage:
    if type(window) is not int or type(reserve) is not int or not 0 <= reserve < window:
        raise ValueError("Expected integer budgets with 0 <= reserve < window")
    if not isinstance(messages, list):
        raise ValueError("Expected a list of text messages")

    model_messages = []
    categories = []
    last_user = None
    for index, item in enumerate(messages):
        # No uncounted model fields or synthetic IDs for unpaired tool observations.
        if (
            not isinstance(item, dict)
            or item.keys() != {"role", "content"}
            or item["role"] not in ("system", "user", "assistant")
            or not isinstance(item["content"], str)
        ):
            raise ValueError("Expected role and text content only for system, user or assistant")
        model_messages.append(ModelMessage(**item))
        categories.append(
            ContextCategory.SYSTEM_PROMPT
            if item["role"] == "system"
            else ContextCategory.CONVERSATION
        )
        if item["role"] == "user":
            last_user = index
    if last_user is not None:
        categories[last_user] = ContextCategory.CURRENT_USER_TASK

    policy = ContextBudgetPolicy(
        profiles=(SimpleNamespace(max_context_tokens=window, max_tokens=reserve),),
        config=ContextBudgetConfig(reserved_output_tokens=reserve),
    )
    try:
        # Selection belongs to the strategy. Keep all optional history atomic.
        result = policy.admit(model_messages, categories, exchange_groups=[0] * len(messages))
    except AgentHubError as exc:
        if exc.code != "AGENT_CONTEXT_BUDGET_EXCEEDED":
            raise
        raise ValueError("Context budget exceeded") from None
    usage = result.usage
    if (
        usage.truncated
        or usage.dropped_exchange_count
        or usage.estimated_input_before != usage.estimated_input_after
        or result.messages != tuple(model_messages)
    ):
        raise ValueError("Context policy did not admit the complete input")
    return usage


def estimate(messages: list[dict]) -> int:
    """Use the same offline policy with an unconstraining window for preselection."""
    return _usage(messages, window=sys.maxsize, reserve=0).estimated_input_before


def admit(messages: list[dict], *, window: int, reserve: int) -> tuple[list[dict], dict]:
    """Return the original messages and text-free counts, or reject the entire request."""
    usage = _usage(messages, window=window, reserve=reserve)
    return messages, {
        "estimated": usage.estimated_input_after,
        "window": usage.context_limit,
        "reserve": usage.reserved_output,
        "available_input": usage.available_input,
        "by_category": {key.value: value for key, value in usage.retained_by_category.items()},
    }
