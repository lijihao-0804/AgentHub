"""Offline synthetic receipts for the native adapter."""

from decimal import Decimal, localcontext
from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.adapters.openai_compatible.usage import (
    estimate_cache_savings,
    estimate_cost,
    normalize_usage,
    pricing_snapshot,
)
from packages.model_gateway.contracts import CostEstimate, ModelUsage

BEIJING = "https://dashscope.aliyuncs.com/compatible-mode/v1"
WORKSPACE = "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
FLASH = "deepseek-v4.1-flash-1017"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"prompt_tokens": 3},
        {"prompt_tokens": 3, "output_tokens": 2},
        {"input_tokens": 3, "completion_tokens": 2},
        {"completion_tokens": 0},
        {"prompt_tokens": False, "completion_tokens": 2},
        {"prompt_tokens": 3, "completion_tokens": -1},
        {"prompt_tokens": "3", "completion_tokens": 0},
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4.0},
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 3},
        {"prompt_tokens": 3, "completion_tokens": 1, "input_tokens": 4},
    ],
)
def test_incomplete_or_conflicting_usage(raw):
    assert normalize_usage(raw) is None


@pytest.mark.parametrize(
    ("details", "hits"),
    [
        ({}, None),
        ({"prompt_tokens_details": {"cached_tokens": 0}}, 0),
        ({"prompt_tokens_details": SimpleNamespace(cached_tokens=7)}, 7),
        ({"cache_read_input_tokens": 5}, 5),
        ({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4}, 6),
        ({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 5}, None),
        ({"prompt_cache_hit_tokens": 0, "cache_read_input_tokens": 1}, None),
        ({"prompt_cache_hit_tokens": True}, None),
        ({"prompt_cache_hit_tokens": 11}, None),
        ({"prompt_cache_hit_tokens": -1}, None),
        ({"prompt_cache_miss_tokens": 2}, None),
    ],
)
def test_cache_evidence(details, hits):
    raw = SimpleNamespace(prompt_tokens=10, completion_tokens=2, **details)
    assert normalize_usage(raw) == ModelUsage(10, 2, 12, hits)


def test_openai_input_details_do_not_double_count_reasoning():
    raw = {
        "input_tokens": 10,
        "output_tokens": 3,
        "input_tokens_details": {"cached_tokens": 4},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    assert normalize_usage(raw) == ModelUsage(10, 3, 13, 4, reasoning_tokens=2)


def _cost(provider, url, model, usage):
    return estimate_cost(
        SimpleNamespace(model=model),
        SimpleNamespace(provider=provider, base_url=url),
        usage,
    )


@pytest.mark.parametrize("url", [BEIJING, WORKSPACE + "/"])
def test_beijing_peak_cache_discount(url):
    with localcontext() as ctx:
        ctx.prec = 2
        for hits, amount in [(0, "0.000036"), (6, "0.0000252"), (10, "0.000018")]:
            cost = _cost("openai_compatible", url, "openai/" + FLASH, ModelUsage(10, 2, 12, hits))
            assert cost == CostEstimate(Decimal(amount), "CNY", is_estimate=True)
    assert _cost("openai-compatible", url, FLASH, ModelUsage(10, 2, 12)) == CostEstimate(
        Decimal("0.000036"), "CNY", is_estimate=True
    )
    for usage in (None, ModelUsage(10, 2, 13, 0)):
        assert _cost("openai-compatible", url, FLASH, usage) is None


@pytest.mark.parametrize("url", [None, "https://api.deepseek.com/v1/"])
def test_deepseek_official_peak_estimate_preserves_cache_hits(url):
    usage = ModelUsage(10, 2, 12, 6)
    assert _cost("deepseek", url, "deepseek/deepseek-flash", usage) == CostEstimate(
        Decimal("0.00002424"), "CNY"
    )
    assert usage.cached_tokens == 6


@pytest.mark.parametrize(
    "provider,model,url,hit_price",
    [
        ("deepseek", "deepseek-flash", None, "0.04"),
        ("openai-compatible", FLASH, WORKSPACE, "0.2"),
        ("openai-compatible", "deepseek-v4.1-flash-1214", BEIJING, None),
    ],
)
def test_rate_card_reconciles_with_frozen_evaluation_arithmetic(provider, model, url, hit_price):
    from packages.evaluation.models import PricingSnapshot
    from packages.evaluation.pricing import price_aggregate_usage

    profile = SimpleNamespace(model=model)
    credential = SimpleNamespace(provider=provider, base_url=url)
    card = pricing_snapshot(profile, credential)
    assert card is not None and "https:" not in str(card)
    signature = card.pop("pricing_signature")
    assert signature == canonical_json_hash(card)
    assert card["model"] == model and card["tier"] == "peak"
    assert card["cached_input_price_per_1m"] == hit_price
    price = PricingSnapshot(
        currency=card["currency"],
        input_price_per_1m=Decimal(card["input_price_per_1m"]),
        output_price_per_1m=Decimal(card["output_price_per_1m"]),
        cached_input_price_per_1m=Decimal(hit_price) if hit_price is not None else None,
    )
    for hits in (0, 1, 500_000, 1_000_000):
        usage = ModelUsage(1_000_000, 1_000_000, 2_000_000, hits)
        expected = price_aggregate_usage(
            price,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=hits,
        )
        cost = estimate_cost(profile, credential, usage)
        assert cost.amount == expected.amount and cost.currency == expected.currency == "CNY"
        savings = estimate_cache_savings(profile, credential, usage)
        if hit_price is None:
            assert savings is None and cost.amount == 10
        else:
            assert cost.amount + savings == 10
            assert savings == Decimal(hits) * (2 - Decimal(hit_price)) / 1_000_000


def test_unknown_price_and_missing_hit_counts_are_not_free():
    profile = SimpleNamespace(model="deepseek-flash")
    credential = SimpleNamespace(provider="deepseek", base_url=None)
    unknown_cache = ModelUsage(5, 2, 7)
    assert estimate_cost(profile, credential, unknown_cache) == CostEstimate(
        Decimal("0.000026"), "CNY", is_estimate=True
    )
    assert estimate_cache_savings(profile, credential, unknown_cache) is None
    for usage in (None, ModelUsage(5, 2, 8, 1)):
        assert estimate_cost(profile, credential, usage) is None
        assert estimate_cache_savings(profile, credential, usage) is None
    credential.base_url = "https://proxy.example.test/v1"
    usage = ModelUsage(5, 2, 7, 5)
    assert pricing_snapshot(profile, credential) is None
    assert estimate_cost(profile, credential, usage) is None
    assert estimate_cache_savings(profile, credential, usage) is None


def test_beijing_voice_rates_and_tier():
    assert _cost(
        "openai-compatible", WORKSPACE, "deepseek-v4.1-flash-1214", ModelUsage(10, 2, 12)
    ) == CostEstimate(Decimal("0.000036"), "CNY")
    assert _cost(
        "openai-compatible", BEIJING, "qwen-flash", ModelUsage(128000, 1, 128001)
    ) == CostEstimate(Decimal("0.0192015"), "CNY")
    assert _cost("openai-compatible", BEIJING, "qwen-flash", ModelUsage(128001, 0, 128001)) is None


@pytest.mark.parametrize(
    ("provider", "url", "model"),
    [
        ("openai", None, "gpt-4o-mini"),
        ("openai-compatible", None, FLASH),
        ("openai-compatible", BEIJING, "deepseek-flash"),
        ("openai-compatible", BEIJING, "auto/" + FLASH),
        ("openai-compatible", BEIJING + "?other=1", FLASH),
        ("openai-compatible", BEIJING.replace("https:", "http:"), FLASH),
        ("openai-compatible", BEIJING.replace(".com", ".com.invalid"), FLASH),
        ("openai-compatible", WORKSPACE.replace("beijing", "shanghai"), FLASH),
        ("openai-compatible", WORKSPACE.replace(".com/", ".com:443/"), FLASH),
        ("openai-compatible", WORKSPACE + "//", FLASH),
        ("openai-compatible", WORKSPACE.replace("workspace", "user@workspace"), FLASH),
        ("deepseek", "https://api.deepseek.com.example/v1", "deepseek-flash"),
        ("deepseek", "https://api.deepseek.com/proxy", "deepseek-flash"),
        ("deepseek", None, FLASH),
    ],
)
def test_unpriced_routes(provider, url, model):
    assert _cost(provider, url, model, ModelUsage(10, 2, 12, 1)) is None
