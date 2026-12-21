"""Shared server-owned limits for immutable agent runtime configuration."""

from __future__ import annotations

from collections.abc import Mapping

DEFAULT_OFFLOAD_THRESHOLD_BYTES = 8_192
MAX_OFFLOAD_THRESHOLD_BYTES = 256_000


def normalize_runtime_opt_ins(runtime: Mapping[str, object]) -> dict[str, object]:
    """Validate even disabled settings, but omit them from canonical specs."""
    result: dict[str, object] = {}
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
        "max_tool_result_tokens": max(
            _MIN_DERIVED_POOL, int(window * TOOL_RESULT_POOL_SHARE)
        ),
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
    "TOOL_RESULT_POOL_SHARE",
    "derive_context_budget",
    "derive_memory_tokens",
    "normalize_runtime_opt_ins",
]
