"""Native token receipts and offline peak CNY estimates, never provider invoices."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from packages.model_gateway.adapters.common.codec import _value
from packages.model_gateway.contracts import CostEstimate, ModelUsage
from packages.model_gateway.egress import ProviderEgressError, effective_provider_base_url
from packages.model_gateway.models import ModelProfile, ProviderCredential


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _cache_hits(raw: Any, inputs: int) -> int | None:
    """A bad optional breakdown invalidates the discount, not the token totals."""
    hits = None
    for value in (
        _value(_value(raw, "prompt_tokens_details"), "cached_tokens"),
        _value(_value(raw, "input_tokens_details"), "cached_tokens"),
        _value(raw, "prompt_cache_hit_tokens"),
        _value(raw, "cache_read_input_tokens"),
    ):
        if value is None:
            continue
        count = _count(value)
        if count is None or count > inputs or (hits is not None and hits != count):
            return None
        hits = count
    misses = _value(raw, "prompt_cache_miss_tokens")
    if misses is not None and (hits is None or _count(misses) != inputs - hits):
        return None
    return hits


def normalize_usage(raw: Any) -> ModelUsage | None:
    """Accept Chat Completions or input/output counters, never guess a missing side."""
    prompt = _value(raw, "prompt_tokens")
    completion = _value(raw, "completion_tokens")
    if prompt is None and completion is None:
        prompt = _value(raw, "input_tokens")
        completion = _value(raw, "output_tokens")
    inputs = _count(prompt)
    outputs = _count(completion)
    if inputs is None or outputs is None:
        return None
    total = inputs + outputs
    for key, expected in (
        ("input_tokens", inputs),
        ("output_tokens", outputs),
        ("total_tokens", total),
    ):
        reported = _value(raw, key)
        if reported is not None and _count(reported) != expected:
            return None
    return ModelUsage(inputs, outputs, total, _cache_hits(raw, inputs))


@dataclass(frozen=True, slots=True)
class _PeakRates:
    # CNY per million. Without a verified discount we use the uncached upper estimate.
    input: Decimal
    output: Decimal
    cached: Decimal | None = None
    max_input: int | None = None


# benchmarks/evaluation/live_pilot.py PRICE_ID and formal_support.py (no discounts).
_FLASH = _PeakRates(Decimal("2"), Decimal("8"))
_BEIJING = {
    # benchmarks/evaluation/experiments/support_refund_rag/pricing-frozen.json
    "deepseek-v4.1-flash-1017": _PeakRates(Decimal("2"), Decimal("8"), Decimal("0.2")),
    # packages/voice/{contracts,profile}.py, first verified Qwen tier only.
    "deepseek-v4.1-flash-1214": _FLASH,
    "qwen-flash": _PeakRates(Decimal("0.15"), Decimal("1.5"), max_input=128_000),
}
_BEIJING_URL = re.compile(
    r"https://(?:dashscope\.aliyuncs\.com|"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cn-beijing\.maas\.aliyuncs\.com)"
    r"/compatible-mode/v1"
)


def _rates(profile: ModelProfile, credential: ProviderCredential) -> _PeakRates | None:
    provider = credential.provider.strip().lower().replace("_", "-")
    try:
        url = effective_provider_base_url(provider, credential.base_url)
    except ProviderEgressError:
        return None
    # Egress canonicalizes default ports and repeated trailing slashes. Only the
    # documented endpoint spelling (with one optional slash) has a frozen tariff.
    if credential.base_url is not None and credential.base_url not in (url, url + "/"):
        return None
    if provider == "deepseek" and url in {
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    }:
        return _FLASH if profile.model.removeprefix("deepseek/") == "deepseek-flash" else None
    if provider == "openai-compatible" and _BEIJING_URL.fullmatch(url):
        return _BEIJING.get(profile.model.removeprefix("openai/"))
    return None


def estimate_cost(
    profile: ModelProfile, credential: ProviderCredential, usage: ModelUsage | None
) -> CostEstimate | None:
    if usage is None or usage.total_tokens != usage.input_tokens + usage.output_tokens:
        return None
    rates = _rates(profile, credential)
    if rates is None or (rates.max_input is not None and usage.input_tokens > rates.max_input):
        return None
    with localcontext() as ctx:
        ctx.prec = max(28, Decimal(usage.total_tokens).adjusted() + 6)
        cost = usage.input_tokens * rates.input + usage.output_tokens * rates.output
        if rates.cached is not None:
            if usage.cached_tokens is None:
                return None
            cost -= usage.cached_tokens * (rates.input - rates.cached)
        return CostEstimate(cost / 1_000_000, "CNY", is_estimate=True)
