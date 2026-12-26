"""CTX43 selection baselines for already authorized, chronological events."""

from collections.abc import Callable
from types import SimpleNamespace

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage

_OPTIONAL = frozenset({"source", "memory", "tool"})


def line(event: dict) -> str:
    return f"[{event['id']}|{event['kind']}] {event['text']}"


def baseline(
    events: list[dict], *, strategy: str, fits: Callable[[list[dict]], bool]
) -> list[dict]:
    """Drop the oldest eligible events until the whole remaining input fits.

    Full never drops anything. Mask removes only tool observations, without
    leaving a citable placeholder. Tail retains a suffix of optional history.
    """
    if strategy not in ("full", "tail", "mask"):
        raise ValueError("Unsupported baseline strategy")
    selected = list(events)
    if fits(selected):
        return selected
    if strategy != "full":
        removable = _OPTIONAL if strategy == "tail" else {"tool"}
        # Walk the original chronology. Randomized event IDs carry no recency.
        dropped = 0
        for index, event in enumerate(events):
            if event["kind"] in removable:
                del selected[index - dropped]
                dropped += 1
                if fits(selected):
                    return selected
    raise ValueError("Context budget exceeded")


def runtime_events(
    events: list[dict], *, system: str, question: str, window: int, reserve: int
) -> list[dict]:
    """Let the runtime choose one exchange per optional event, newest first.

    The runtime requires its newest conversation exchange to fit. Protected
    facts use a mandatory budget category while retaining the user role.
    """
    if type(window) is not int or type(reserve) is not int or not 0 <= reserve < window:
        raise ValueError("Expected integer budgets with 0 <= reserve < window")
    messages = [
        ModelMessage(role="system", content=system),
        *(ModelMessage(role="user", content=line(event)) for event in events),
        ModelMessage(role="user", content=question),
    ]
    categories = [ContextCategory.SYSTEM_PROMPT]
    categories.extend(
        ContextCategory.CONVERSATION
        if event["kind"] in _OPTIONAL
        else ContextCategory.RUNTIME_POLICY
        for event in events
    )
    categories.append(ContextCategory.CURRENT_USER_TASK)
    policy = ContextBudgetPolicy(
        profiles=(SimpleNamespace(max_context_tokens=window, max_tokens=reserve),),
        config=ContextBudgetConfig(reserved_output_tokens=reserve),
    )
    try:
        result = policy.admit(messages, categories)
    except AgentHubError as exc:
        if exc.code != "AGENT_CONTEXT_BUDGET_EXCEEDED":
            raise
        raise ValueError("Context budget exceeded") from None

    # Match whole admitted messages in order, without parsing their contents.
    retained = []
    cursor = 1
    for event, message in zip(events, messages[1:-1], strict=True):
        if cursor < len(result.messages) - 1 and result.messages[cursor] == message:
            retained.append(event)
            cursor += 1
        elif event["kind"] not in _OPTIONAL:
            raise ValueError("Protected event missing from admitted context")
    if (
        cursor != len(result.messages) - 1
        or result.messages[0] != messages[0]
        or result.messages[-1] != messages[-1]
    ):
        raise ValueError("Unexpected runtime message projection")
    return retained
