"""Pure AgentVersion fields shared by publication and historical decoding.

These functions neither resolve LATEST nor consult current deployment settings.
"""

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from packages.agent_runtime.runtime_config import (
    DEFAULT_RUNTIME_LIMITS,
    MAX_RUN_COST_LIMIT_MICRO_USD,
    MAX_RUNTIME_LIMITS,
)
from packages.knowledge.contracts import LOCAL_EVIDENCE_SELECTORS
from packages.model_gateway.contracts import RetryPolicy

SUMMARY_FIELDS = MappingProxyType(
    {
        "enabled": True,
        "policy_version": "thread_summary_policy_v1",
        "prompt_version": "summary_candidate_zh_v1",
        "validator_version": "summary_mechanical_v1",
        "tokenizer_id": "approx_language_v1",
        "tokenizer_version": 1,
        "soft_trigger_percent": 70,
        "hard_trigger_percent": 85,
        "target_percent": 55,
    }
)


def runtime_limits(value: Mapping[str, Any]) -> dict[str, int | None]:
    limits: dict[str, int | None] = {}
    for key, default in DEFAULT_RUNTIME_LIMITS.items():
        count = value.get(key, default)
        if type(count) is not int or not 1 <= count <= MAX_RUNTIME_LIMITS[key]:
            raise ValueError(key)
        limits[key] = count
    cost = value.get("max_cost_micro_usd")
    if cost is not None and (
        type(cost) is not int or not 1 <= cost <= MAX_RUN_COST_LIMIT_MICRO_USD
    ):
        raise ValueError("max_cost_micro_usd")
    limits["max_cost_micro_usd"] = cost
    return limits


def retry_policy(value: Mapping[str, Any]) -> RetryPolicy:
    if not isinstance(value, Mapping) or set(value) - {"max_attempts"}:
        raise ValueError("retry_policy")
    attempts = value.get("max_attempts", 1)
    if type(attempts) is not int:
        raise ValueError("max_attempts")
    return RetryPolicy(max_attempts=attempts)


def prompt_fields(prompt: Mapping[str, Any]) -> tuple[str, int]:
    if not isinstance(prompt, Mapping):
        raise ValueError("prompt")
    text = prompt.get("system_prompt", prompt.get("system"))
    version = prompt.get("prompt_version", prompt.get("version", 1))
    if not isinstance(text, str) or not text.strip() or type(version) is not int or version < 1:
        raise ValueError("prompt")
    return text, version


def validate_per_hop(retrieval: Mapping[str, Any]) -> None:
    # Anchored selection is direct. The historical selector switch belongs
    # exclusively to per_hop_rerank, including when decoding frozen versions.
    if retrieval.get("evidence_set_selector") in LOCAL_EVIDENCE_SELECTORS:
        budget = retrieval.get("context_budget_bytes")
        candidates = retrieval.get("candidate_top_k")
        final = retrieval.get("final_top_k")
        if (
            retrieval.get("evidence_projection") is not None
            or type(budget) is not int
            or not 2 <= budget <= 64_000
            or type(final) is not int
            or final != 4
            or type(candidates) is not int
            or not 5 <= candidates <= 20
        ):
            raise ValueError(retrieval["evidence_set_selector"])
    if retrieval.get("evidence_set_selector") == "anchored_per_hop":
        budget = retrieval.get("context_budget_bytes")
        final = retrieval.get("final_top_k")
        candidates = retrieval.get("candidate_top_k")
        if (
            retrieval.get("retrieval_strategy") != "HYBRID_RERANK"
            or retrieval.get("evidence_projection") is not None
            or retrieval.get("rerank_method") is not None
            or type(budget) is not int
            or not 2 <= budget <= 64_000
            or type(final) is not int
            or type(candidates) is not int
            or not 1 <= final <= min(candidates, 10)
            or candidates > 20
        ):
            raise ValueError("anchored_per_hop")
    if "per_hop_complementary" in retrieval and (
        retrieval.get("evidence_set_selector") != "per_hop_rerank"
        or type(retrieval["per_hop_complementary"]) is not bool
    ):
        raise ValueError("per_hop_complementary")


def pinned_snapshot_fields(bindings: Sequence[Mapping[str, Any]]) -> dict[str, list]:
    """Only already pinned bindings contribute to the legacy tool projection."""
    refs = [
        {"snapshot_id": item["snapshot_id"], "snapshot_hash": item["snapshot_hash"]}
        for item in bindings
        if item["binding_mode"] == "PINNED"
    ]
    return {
        "knowledge_snapshot_ids": [item["snapshot_id"] for item in refs],
        "knowledge_snapshots": refs,
    }
