"""KV-friendly context 4-arm cache & cost evaluation harness (E5).

Directly tests Chapter 7 Table 7-4 / Experiment 7-10 on AgentHub's KV-friendly
context architecture:
  1. unstable_prefix_full_history  (baseline)
  2. stable_prefix_only            (KV-friendly frozen prefix)
  3. compress_history_only         (unstable prefix + history compression)
  4. stable_prefix_and_compress    (KV-friendly prefix + history compression)

Explicitly checks whether history compression invalidates cached prefix reuse
and increases net cost compared to ``stable_prefix_only``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.model_config import (
    EvaluationTaskKind,
    EvaluationTaskPolicy,
    apply_task_policy,
    resolve_task_policy,
)
from packages.model_gateway.contracts import (
    CapabilityRequirements,
    ModelGateway,
    ModelMessage,
    ModelRequest,
    ResolvedModelExecutionPlan,
)


class KVCacheExperimentArm(StrEnum):
    UNSTABLE_PREFIX_FULL_HISTORY = "unstable_prefix_full_history"
    STABLE_PREFIX_ONLY = "stable_prefix_only"
    COMPRESS_HISTORY_ONLY = "compress_history_only"
    STABLE_PREFIX_AND_COMPRESS = "stable_prefix_and_compress"


@dataclass(frozen=True, slots=True)
class TokenPricing:
    """Per-1M token pricing in CNY (or any consistent currency)."""

    currency: str
    input_price_per_1m: Decimal
    cached_input_price_per_1m: Decimal
    output_price_per_1m: Decimal

    def compute_cost(self, *, input_tokens: int, cached_tokens: int, output_tokens: int) -> Decimal:
        safe_cached = min(max(cached_tokens, 0), max(input_tokens, 0))
        uncached = max(input_tokens - safe_cached, 0)
        million = Decimal("1000000")
        return (
            Decimal(uncached) * self.input_price_per_1m / million
            + Decimal(safe_cached) * self.cached_input_price_per_1m / million
            + Decimal(max(output_tokens, 0)) * self.output_price_per_1m / million
        )


@dataclass(frozen=True, slots=True)
class TurnUsageRecord:
    turn_index: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0

    @property
    def uncached_input_tokens(self) -> int:
        return max(self.input_tokens - min(self.cached_tokens, self.input_tokens), 0)


@dataclass(frozen=True, slots=True)
class KVArmSummary:
    arm: KVCacheExperimentArm
    turns: int
    total_input_tokens: int
    total_cached_tokens: int
    total_uncached_input_tokens: int
    total_output_tokens: int
    total_reasoning_tokens: int
    cache_hit_rate: float
    total_cost: Decimal
    currency: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm.value,
            "turns": self.turns,
            "total_input_tokens": self.total_input_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_uncached_input_tokens": self.total_uncached_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_reasoning_tokens": self.total_reasoning_tokens,
            "cache_hit_rate": round(self.cache_hit_rate, 4),
            "total_cost": str(self.total_cost.quantize(Decimal("0.000001"))),
            "currency": self.currency,
        }


def build_arm_messages(
    *,
    arm: KVCacheExperimentArm,
    base_system_prompt: str,
    turn_index: int,
    history_turns: Sequence[tuple[str, str]],
    current_user_turn: str,
    compress_max_chars: int = 120,
    arm_salt: str | None = None,
) -> tuple[ModelMessage, ...]:
    """Construct messages for one turn under the specified KV-cache experiment arm."""

    stable_prefix = arm in {
        KVCacheExperimentArm.STABLE_PREFIX_ONLY,
        KVCacheExperimentArm.STABLE_PREFIX_AND_COMPRESS,
    }
    compress_history = arm in {
        KVCacheExperimentArm.COMPRESS_HISTORY_ONLY,
        KVCacheExperimentArm.STABLE_PREFIX_AND_COMPRESS,
    }

    salt_header = f"[arm_salt={arm_salt}]\n" if arm_salt else ""
    nonce = f"[turn_nonce={turn_index}][ephemeral_clock=2026-12-01T16:00:{turn_index:02d}Z]\n"
    system_content = (
        f"{salt_header}{base_system_prompt}"
        if stable_prefix
        else f"{salt_header}{nonce}{base_system_prompt}"
    )
    messages: list[ModelMessage] = [ModelMessage(role="system", content=system_content)]

    for idx, (user_msg, assistant_msg) in enumerate(history_turns):
        if compress_history and idx < len(history_turns) - 1:
            u_text = (
                user_msg[:compress_max_chars] + "...[compressed]"
                if len(user_msg) > compress_max_chars
                else user_msg
            )
            a_text = (
                assistant_msg[:compress_max_chars] + "...[compressed]"
                if len(assistant_msg) > compress_max_chars
                else assistant_msg
            )
        else:
            u_text, a_text = user_msg, assistant_msg
        messages.append(ModelMessage(role="user", content=u_text))
        messages.append(ModelMessage(role="assistant", content=a_text))

    messages.append(ModelMessage(role="user", content=current_user_turn))
    return tuple(messages)


def summarize_arm(
    arm: KVCacheExperimentArm,
    records: Sequence[TurnUsageRecord],
    pricing: TokenPricing,
) -> KVArmSummary:
    total_input = sum(r.input_tokens for r in records)
    total_cached = sum(min(r.cached_tokens, r.input_tokens) for r in records)
    total_uncached = total_input - total_cached
    total_output = sum(r.output_tokens for r in records)
    total_reasoning = sum(r.reasoning_tokens for r in records)
    hit_rate = (total_cached / total_input) if total_input > 0 else 0.0
    cost = pricing.compute_cost(
        input_tokens=total_input,
        cached_tokens=total_cached,
        output_tokens=total_output,
    )
    return KVArmSummary(
        arm=arm,
        turns=len(records),
        total_input_tokens=total_input,
        total_cached_tokens=total_cached,
        total_uncached_input_tokens=total_uncached,
        total_output_tokens=total_output,
        total_reasoning_tokens=total_reasoning,
        cache_hit_rate=hit_rate,
        total_cost=cost,
        currency=pricing.currency,
    )


def compare_kv_arms(summaries: Sequence[KVArmSummary]) -> dict[str, Any]:
    """Compare all KV-cache arms against baseline and detect cache-invalidation paradox."""

    by_arm = {s.arm: s for s in summaries}
    baseline = by_arm.get(KVCacheExperimentArm.UNSTABLE_PREFIX_FULL_HISTORY)
    rows: list[dict[str, Any]] = []
    for summary in summaries:
        row = summary.to_dict()
        if baseline is not None and baseline.total_cost > 0:
            savings = float((baseline.total_cost - summary.total_cost) / baseline.total_cost)
            row["savings_vs_baseline_pct"] = round(savings * 100.0, 2)
        else:
            row["savings_vs_baseline_pct"] = None
        rows.append(row)

    stable_only = by_arm.get(KVCacheExperimentArm.STABLE_PREFIX_ONLY)
    both = by_arm.get(KVCacheExperimentArm.STABLE_PREFIX_AND_COMPRESS)
    compression_broke_cache = (
        stable_only is not None and both is not None and both.total_cost > stable_only.total_cost
    )
    return {
        "arms": rows,
        "compression_broke_cache": compression_broke_cache,
        "best_arm": (min(summaries, key=lambda s: s.total_cost).arm.value if summaries else None),
    }


async def run_kv_cache_arm(
    *,
    arm: KVCacheExperimentArm,
    gateway: ModelGateway,
    context: WorkspaceExecutionContext,
    model_plan: ResolvedModelExecutionPlan,
    base_system_prompt: str,
    scripted_user_turns: Sequence[str],
    pricing: TokenPricing,
    max_budget_cny: Decimal = Decimal("2.00"),
    arm_salt: str | None = None,
    task_policy: EvaluationTaskPolicy | None = None,
) -> KVArmSummary:
    """Execute a multi-turn KV-cache experiment arm with a hard cost ceiling."""

    policy = task_policy or resolve_task_policy(EvaluationTaskKind.KV_CACHE_BENCHMARK)
    effective_plan, request_mode = apply_task_policy(model_plan, policy)
    history: list[tuple[str, str]] = []
    records: list[TurnUsageRecord] = []
    spent = Decimal("0")

    for idx, user_turn in enumerate(scripted_user_turns, start=1):
        if spent >= max_budget_cny:
            break
        messages = build_arm_messages(
            arm=arm,
            base_system_prompt=base_system_prompt,
            turn_index=idx,
            history_turns=history,
            current_user_turn=user_turn,
            arm_salt=arm_salt,
        )
        response = await gateway.generate_resolved(
            context,
            effective_plan,
            ModelRequest(
                messages=messages,
                required_capabilities=CapabilityRequirements(),
                request_mode=request_mode,
            ),
        )
        usage = response.usage
        inp = (usage.input_tokens or 0) if usage else 0
        cached = (usage.cached_tokens or 0) if usage else 0
        out = (usage.output_tokens or 0) if usage else 0
        records.append(TurnUsageRecord(idx, inp, cached, out))
        spent += pricing.compute_cost(input_tokens=inp, cached_tokens=cached, output_tokens=out)
        history.append((user_turn, response.content or ""))

    return summarize_arm(arm, records, pricing)


__all__ = [
    "KVArmSummary",
    "KVCacheExperimentArm",
    "TokenPricing",
    "TurnUsageRecord",
    "build_arm_messages",
    "compare_kv_arms",
    "run_kv_cache_arm",
    "summarize_arm",
]
