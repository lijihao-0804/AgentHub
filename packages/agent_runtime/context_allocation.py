"""Versioned CE-06 admission ceilings and private, content-free trace fields.

Weights are starting hypotheses, not provider measurements. Reserve a fifth
for instructions, schemas and the current question. Shift optional capacity
toward history, citations or tool observations according to task. Planning
gets extra space on multi-step tasks. Keep stale recall small in every mode.
No implicit borrowing: percentages sum to 100, round down (floor zero even
on tiny windows), and absolute ceilings bound long-window cost. A cap is
never a promise to fill the pool. Change weights only under a new version.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from packages.agent_runtime.context_budget import ContextBudgetUsage


@dataclass(frozen=True, slots=True)
class Allocation:
    mandatory: int
    conversation: int
    working: int
    retrieval: int
    tool: int
    memory: int


_WEIGHTS = {
    "chat_v1": Allocation(20, 55, 5, 7, 5, 8),
    "rag_v1": Allocation(20, 18, 5, 42, 10, 5),
    "tool_v1": Allocation(20, 15, 10, 15, 35, 5),
}
_CEILINGS = Allocation(32768, 98304, 8192, 65536, 65536, 4096)
PROFILES = ("legacy", *_WEIGHTS)


def validate_profile(profile: object) -> str:
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("invalid allocation_profile")
    return profile


def resolve_allocation(input_limit_tokens: int, profile: str) -> Allocation | None:
    """Use the primary/fallback intersection after output and policy reserves."""
    if validate_profile(profile) == "legacy":
        return None
    if type(input_limit_tokens) is not int or input_limit_tokens <= 0:
        raise ValueError("expected a positive effective input limit")
    return Allocation(
        **{
            key: min(input_limit_tokens * weight // 100, getattr(_CEILINGS, key))
            for key, weight in asdict(_WEIGHTS[profile]).items()
        }
    )


def fixed_input_limit(profiles: Sequence[Any], reserved: int) -> int:
    """Mirror fixed admission, including the largest fallback output allowance."""
    windows = [p.capabilities.max_context_tokens for p in profiles]
    if not windows or any(type(w) is not int or w <= 0 for w in windows):
        raise ValueError("missing fixed model context window")
    limit = min(windows) - max(reserved, *(p.max_tokens for p in profiles))
    if limit <= 0:
        raise ValueError("no effective input window")
    return limit


def new_publish_budget(
    budget: dict[str, Any],
    sources: Mapping[str, str],
    input_limit_tokens: int,
    profile: str,
    memory: dict[str, Any] | None,
) -> None:
    """Finalize fresh draft dictionaries only. Preserve explicit tighter limits."""
    caps = resolve_allocation(input_limit_tokens, profile)
    if caps is not None:
        for key, limit in (
            ("max_retrieval_tokens", caps.retrieval),
            ("max_tool_result_tokens", caps.tool),
        ):
            if sources[key] != "CUSTOM":
                budget[key] = max(1, limit)
    if memory is None or not memory.get("long_term_memory"):
        return
    if caps is not None and memory.get("max_memory_tokens_source") != "CUSTOM":
        # Frozen storage requires a positive integer. Admission still clamps to zero.
        memory["max_memory_tokens"] = max(1, caps.memory)
    elif memory.get("max_memory_tokens") is None:
        if memory.get("max_memory_tokens_source") == "CUSTOM":
            raise ValueError("missing custom memory limit")
        memory["max_memory_tokens"] = max(1, min(4096, input_limit_tokens * 8 // 100))
    value = memory["max_memory_tokens"]
    if type(value) is not int or value < 1:
        raise ValueError("invalid independent memory limit")


def allocation_telemetry(usage: ContextBudgetUsage) -> dict[str, Any]:
    """Private trace only. Keep denominator semantics separate across generations."""
    return {
        "allocation_profile": usage.allocation_profile,
        "available_input": usage.available_input,
        # The production redactor drops every input-named field. Publish only
        # the validated numeric budget under a content-free metric name too.
        **(
            {"window_capacity_tokens": usage.available_input}
            if type(usage.available_input) is int and usage.available_input > 0
            else {}
        ),
        "window_utilization": usage.window_utilization,
        "window_utilization_basis": (
            "WORKING_INPUT_LIMIT" if usage.context_policy_version else "CONTEXT_LIMIT"
        ),
        "truncated_by_category": {key.value: n for key, n in usage.truncated_by_category.items()},
    }
