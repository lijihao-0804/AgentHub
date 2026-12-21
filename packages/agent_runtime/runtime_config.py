"""Shared server-owned limits for immutable agent runtime configuration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from pydantic.json_schema import SkipJsonSchema

from packages.agent_runtime.context_allocation import validate_profile
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH

DEFAULT_OFFLOAD_THRESHOLD_BYTES = 8_192
MAX_OFFLOAD_THRESHOLD_BYTES = 256_000
MEMORY_EXTRACTOR_VERSION = "memory_extractor_v1"


def reserved_runtime_tool_names(runtime: Mapping[str, object] | None = None) -> set[str]:
    """Worker templates exclude every runtime tool. Publication keeps legacy opt-ins."""
    names = {"delegate_research_subtasks", THREAD_HISTORY_SEARCH}
    offload = runtime.get("tool_output_offload") if runtime is not None else None
    if runtime is None or (isinstance(offload, Mapping) and offload.get("enabled") is True):
        names.update(("read_artifact", "read_tool_artifact"))
    if runtime is None or runtime.get("working_state_enabled") is True:
        names.add("plan_task")
    if runtime is None or runtime.get("deferred_tool_threshold"):
        names.add("search_tools")
    return names


def extractor_profile_id(value: object, *, enabled: bool) -> str:
    """Keep UUIDs JSON-native across API dumps, drafts and canonical snapshots."""
    if not enabled or not isinstance(value, str):
        raise ValueError("An extractor profile requires long-term memory and a UUID")
    parsed = UUID(value)
    if not parsed.int:
        raise ValueError("Invalid extractor profile")
    return str(parsed)


def active_memory_tags(value: object, *, enabled: bool) -> list[str]:
    """Canonicalize the same tags used for conditional memory admission."""
    from packages.memory.admission import contains_secret

    if not enabled or not isinstance(value, list) or len(value) > 16:
        raise ValueError("Invalid active memory scope")
    tags: set[str] = set()
    for raw in value:
        if not isinstance(raw, str) or not raw.isprintable():
            raise ValueError("Invalid memory tag")
        tag = raw.strip().lower()
        if not tag or len(tag) > 64 or contains_secret(raw) or contains_secret(tag):
            raise ValueError("Invalid memory tag")
        tags.add(tag)
    return sorted(tags)


def normalize_runtime_opt_ins(runtime: Mapping[str, object]) -> dict[str, object]:
    """Validate even disabled settings, but omit them from canonical specs."""
    result: dict[str, object] = {}
    profile = validate_profile(runtime.get("allocation_profile", "legacy"))
    if profile != "legacy":
        result["allocation_profile"] = profile
    for name, low, high in (
        ("deferred_tool_threshold", 1, 256),
        ("max_wall_seconds", 1, 86_400),
        ("tool_loop_repetitions", 2, 8),
    ):
        if name in runtime:
            setting = runtime[name]
            if type(setting) is not int or not low <= setting <= high:
                raise ValueError(f"Invalid {name}")
            result[name] = setting
    if "subagents" in runtime:
        if "research_subagents" in runtime or runtime.get("support_answer_policy") is not None:
            raise ValueError("Incompatible delegation policy")
        subagents = SubagentsConfig.model_validate(runtime["subagents"])
        if subagents.enabled:
            result["subagents"] = subagents.model_dump(exclude_none=True)
    if "research_subagents" in runtime:
        block = runtime["research_subagents"]
        if not isinstance(block, Mapping):
            raise ValueError("Invalid research_subagents block")
        research = ResearchSubagentsConfig.model_validate(dict(block))
        if research.enabled:
            if runtime.get("support_answer_policy") is not None:
                raise ValueError("Research delegation is unavailable for Support")
            result["research_subagents"] = research.model_dump(exclude_none=True)
    working = runtime.get("working_state_enabled", False)
    if not isinstance(working, bool):
        raise ValueError("Invalid working_state_enabled")
    if working:
        result["working_state_enabled"] = True
    calibration = runtime.get("token_calibration_enabled", False)
    if not isinstance(calibration, bool):
        raise ValueError("Invalid token_calibration_enabled")
    if calibration:
        result["token_calibration_enabled"] = True
    if "tool_output_offload" not in runtime:
        return result
    value = runtime["tool_output_offload"]
    if not isinstance(value, Mapping) or not set(value) <= {"enabled", "threshold_bytes"}:
        raise ValueError("Invalid tool_output_offload block")
    enabled = value.get("enabled")
    threshold = value.get("threshold_bytes", DEFAULT_OFFLOAD_THRESHOLD_BYTES)
    if (
        not isinstance(enabled, bool)
        or isinstance(threshold, bool)
        or not isinstance(threshold, int)
        or not 1 <= threshold <= MAX_OFFLOAD_THRESHOLD_BYTES
    ):
        raise ValueError("Invalid tool_output_offload settings")
    if enabled:
        result["tool_output_offload"] = {"enabled": True, "threshold_bytes": threshold}
    return result


DEFAULT_RUNTIME_LIMITS: dict[str, int] = {
    "max_steps": 8,
    "max_tool_calls": 12,
    "max_identical_calls": 2,
    "max_parallel_reads": 3,
}

MAX_RUNTIME_LIMITS: dict[str, int] = {
    "max_steps": 32,
    "max_tool_calls": 64,
    "max_identical_calls": 4,
    "max_parallel_reads": 8,
}

# A per-run spend ceiling, in micro-USD (1_000_000 == USD 1.00).
#
# Integer micro-USD rather than a fractional dollar amount because this value is
# frozen into a published agent version and hashed: an integer has exactly one
# representation, a float has several, and a spend limit is the last place where
# rounding should be a matter of opinion.
#
# ``None`` means no ceiling, which is what every existing agent has: the limit
# is opt-in, so nothing published before it existed changes behaviour.
DEFAULT_RUN_COST_LIMIT_MICRO_USD: int | None = None
MAX_RUN_COST_LIMIT_MICRO_USD = 100_000_000  # USD 100 per run

_Constraint = Annotated[str, StringConstraints(min_length=1, max_length=400)]


class ResearchSubagentsConfig(BaseModel):
    """Parent task envelope and delegation limits shared by API, publish and replay."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    enabled: bool
    parent_budget_micro_usd: int = Field(default=2_000_000, ge=1, le=MAX_RUN_COST_LIMIT_MICRO_USD)
    worker_attempt_upper_bound_micro_usd: (
        Annotated[int, Field(gt=0, le=MAX_RUN_COST_LIMIT_MICRO_USD)] | SkipJsonSchema[None]
    ) = Field(default_factory=lambda: None)
    worker_model_profile_id: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @field_validator("worker_model_profile_id", "worker_attempt_upper_bound_micro_usd")
    @classmethod
    def validate_worker_override(cls, value: str | int | None) -> str | int:
        from uuid import UUID

        if value is None:
            raise ValueError("Omit unset worker settings")
        if isinstance(value, str):
            return str(UUID(value))
        return value

    max_steps_per_worker: int = Field(default=4, ge=1, le=6)
    per_worker_timeout_seconds: float = Field(default=45.0, ge=0.05, le=120)
    constraints: list[_Constraint] = Field(default_factory=list, max_length=12)
    must_include: list[_Constraint] = Field(default_factory=list, max_length=12)
    exclude: list[_Constraint] = Field(default_factory=list, max_length=12)
    scope: _Constraint | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @field_validator("constraints", "must_include", "exclude", "scope")
    @classmethod
    def validate_parent_text(cls, value: list[str] | str | None) -> list[str] | str:
        if value is None:
            raise ValueError("Omit scope or supply a non-empty string")
        entries = value if isinstance(value, list) else [value]
        if any(not entry.strip() or "\x00" in entry for entry in entries):
            raise ValueError("Invalid parent constraint")
        return [entry.strip() for entry in entries] if isinstance(value, list) else value.strip()


class WorkerTemplateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    template_id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,47}$")
    system_prompt: str = Field(min_length=1, max_length=1600)
    allowed_tools: list[Annotated[str, StringConstraints(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=8
    )

    @field_validator("system_prompt")
    @classmethod
    def nonempty_prompt(cls, prompt):
        if not prompt.strip() or "\x00" in prompt:
            raise ValueError("Invalid worker instructions")
        return prompt.strip()

    @field_validator("allowed_tools")
    @classmethod
    def exact_bindings(cls, names):
        if len(set(names)) != len(names) or set(names) & reserved_runtime_tool_names():
            raise ValueError("Invalid worker tool bindings")
        return sorted(names)


class SubagentsConfig(ResearchSubagentsConfig):
    """Opt-in templates with explicit, publish-verified read permissions."""

    templates: list[WorkerTemplateConfig] = Field(min_length=1, max_length=8)

    @field_validator("templates")
    @classmethod
    def unique_roles(cls, templates):
        if len({t.template_id for t in templates}) != len(templates):
            raise ValueError("Repeated worker template")
        return sorted(templates, key=lambda t: t.template_id)


DEFAULT_CONTEXT_BUDGET: dict[str, int] = {
    "reserved_output_tokens": 2_000,
    "max_retrieval_tokens": 5_000,
    "max_tool_result_tokens": 4_000,
}

# Shares of the smallest model window allocated to each pool when a newly
# published version does not customize the pool values. Pre-registered in
# benchmarks/public_rag/results/budget-unify-20261025/protocol.json; the
# numbers only change through a new pre-registration. The legacy fixed
# defaults above stay as the floor baseline for explicitly configured
# versions (their frozen numbers are never rewritten).
EVIDENCE_POOL_SHARE = 0.25
TOOL_RESULT_POOL_SHARE = 0.15
MEMORY_POOL_SHARE = 0.08
_MIN_DERIVED_POOL = 500


def derive_context_budget(window_tokens: int) -> dict[str, int]:
    """Derive pool sizes from the model window (approx-token units)."""
    window = int(window_tokens)
    if window <= 0:
        raise ValueError("window_tokens must be positive")
    return {
        "reserved_output_tokens": DEFAULT_CONTEXT_BUDGET["reserved_output_tokens"],
        "max_retrieval_tokens": max(_MIN_DERIVED_POOL, int(window * EVIDENCE_POOL_SHARE)),
        "max_tool_result_tokens": max(_MIN_DERIVED_POOL, int(window * TOOL_RESULT_POOL_SHARE)),
    }


def derive_memory_tokens(window_tokens: int) -> int:
    window = int(window_tokens)
    if window <= 0:
        raise ValueError("window_tokens must be positive")
    return max(_MIN_DERIVED_POOL, int(window * MEMORY_POOL_SHARE))


# Server-owned ceiling for newly published long-term-memory-enabled versions.
# It is deliberately outside DEFAULT_CONTEXT_BUDGET so memory-off versions keep
# their historical resolved-spec hash and shared evidence semantics.
DEFAULT_MEMORY_TOKENS = 1_500

MAX_CONTEXT_BUDGET: dict[str, int] = {
    "reserved_output_tokens": 128_000,
    "max_retrieval_tokens": 128_000,
    "max_tool_result_tokens": 128_000,
}

# Memory is opt-in per agent, and every flag defaults off.
#
# Defaults for omitted fields in existing drafts and immutable versions. New
# drafts receive a user-scoped policy explicitly at creation.
DEFAULT_MEMORY_CONFIG: dict[str, bool] = {
    "thread_history_search": False,
    "long_term_memory": False,
}

__all__ = [
    "DEFAULT_CONTEXT_BUDGET",
    "DEFAULT_MEMORY_CONFIG",
    "DEFAULT_MEMORY_TOKENS",
    "DEFAULT_OFFLOAD_THRESHOLD_BYTES",
    "DEFAULT_RUNTIME_LIMITS",
    "DEFAULT_RUN_COST_LIMIT_MICRO_USD",
    "EVIDENCE_POOL_SHARE",
    "MAX_CONTEXT_BUDGET",
    "MAX_OFFLOAD_THRESHOLD_BYTES",
    "MAX_RUNTIME_LIMITS",
    "MAX_RUN_COST_LIMIT_MICRO_USD",
    "MEMORY_POOL_SHARE",
    "ResearchSubagentsConfig",
    "TOOL_RESULT_POOL_SHARE",
    "derive_context_budget",
    "derive_memory_tokens",
    "normalize_runtime_opt_ins",
    "reserved_runtime_tool_names",
]
