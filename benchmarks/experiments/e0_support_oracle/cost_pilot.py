"""E0 Bailian 10-item cost pilot (the mandatory pre-batch price sample).

Reads 10 SMOKE questions, asks the configured Bailian 1214 model (thinking disabled) for a
colloquial paraphrase, records the real ``usage`` returned by the provider and converts
it with the published per-1M-token tariff to estimate the 210-item budget.

The pilot is a metadata measurement only: its paraphrases are NOT merged into the frozen
dataset (the template families stay the single source of truth).
"""

from __future__ import annotations

import argparse
import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)
from benchmarks.experiments.e0_support_oracle.dataset import build_split

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE_PATH = ROOT / "docs" / "reviews" / "evidence" / "exp-e0" / "cost_pilot_1214.json"
ENV_PATH = ROOT / ".env"

MODEL = BAILIAN_MODEL
MAX_OUTPUT_TOKENS = 200
INPUT_CNY_PER_1M = Decimal("2")
OUTPUT_CNY_PER_1M = Decimal("8")
SOFT_BUDGET_CNY = Decimal("25.0")
HARD_BUDGET_CNY = Decimal("30.0")
SAMPLE_SIZE = 10

SYSTEM_PROMPT = (
    "你是客服对话数据改写员。把用户请求改写得更口语化、自然，保持订单号、客户编号等实体不变。"
    "只输出改写后的一句话，不要解释。"
)


def _load_env(path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'").strip('"')
    return values


def _post_chat(
    client: httpx.Client,
    *,
    base_url: str,
    api_key: str,
    text: str,
) -> tuple[dict[str, Any], float]:
    started = time.perf_counter()
    response = client.post(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_OUTPUT_TOKENS,
        },
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    response.raise_for_status()
    return response.json(), latency_ms


def run_cost_pilot(*, write: bool = True, out_path: Path | None = None) -> dict[str, Any]:
    env = _load_env()
    base_url = env.get("AGENTHUB_RAG_BASE_URL", "")
    api_key = env.get("AGENTHUB_RAG_API_KEY", "")
    if not base_url or not api_key:
        raise SystemExit("missing AGENTHUB_RAG_BASE_URL / AGENTHUB_RAG_API_KEY")

    cases = sorted(build_split("SMOKE"), key=lambda it: it["case_key"])[:SAMPLE_SIZE]
    calls: list[dict[str, Any]] = []
    total_in = total_out = 0
    with httpx.Client(timeout=60.0) as client:
        for case in cases:
            text = case["turns"][0]
            payload, latency_ms = _post_chat(
                client, base_url=base_url, api_key=api_key, text=text
            )
            usage = payload.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            total_in += prompt_tokens
            total_out += completion_tokens
            choice = (payload.get("choices") or [{}])[0]
            finish_reason = choice.get("finish_reason")
            content = ((choice.get("message") or {}).get("content") or "").strip()
            calls.append(
                {
                    "case_key": case["case_key"],
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": int(
                        usage.get("total_tokens") or prompt_tokens + completion_tokens
                    ),
                    "latency_ms": latency_ms,
                    "finish_reason": finish_reason,
                    "output_limit_reached": finish_reason == "length",
                    "output_chars": len(content),
                }
            )

    total_cost = (
        Decimal(total_in) * INPUT_CNY_PER_1M / Decimal(1_000_000)
        + Decimal(total_out) * OUTPUT_CNY_PER_1M / Decimal(1_000_000)
    )
    avg_cost = total_cost / Decimal(len(calls) or 1)
    projected_210 = avg_cost * Decimal(210)
    report = {
        "pilot": "e0-bailian-cost-pilot-1214-v1",
        "model": MODEL,
        "request_config": {
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_OUTPUT_TOKENS,
        },
        "sample_size": len(calls),
        "price_snapshot": {
            "input_cny_per_1m": str(INPUT_CNY_PER_1M),
            "output_cny_per_1m": str(OUTPUT_CNY_PER_1M),
            "rate_applied_model": "deepseek-v4.1-flash-1214",
            "rate_snapshot_verified_for_model": True,
            "pricing_basis": "peak-time, no cache discount or free quota",
            "source": (
                "https://help.aliyun.com/zh/model-studio/model-pricing "
                "(Beijing, deepseek-v4.1-flash-1214, lines 1772-1776; checked 2026-12-17)"
            ),
        },
        "truncated_call_count": sum(1 for call in calls if call["output_limit_reached"]),
        "usage_totals": {"prompt_tokens": total_in, "completion_tokens": total_out},
        "total_cost_cny": str(total_cost),
        "avg_cost_cny_per_item": str(avg_cost),
        "projected_cost_cny_for_210_items": str(projected_210),
        "budget": {
            "soft_budget_cny": str(SOFT_BUDGET_CNY),
            "hard_budget_cny": str(HARD_BUDGET_CNY),
            "within_hard_budget": projected_210 <= HARD_BUDGET_CNY,
        },
        "calls": calls,
    }
    if write:
        target = out_path or EVIDENCE_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args()
    report = run_cost_pilot(write=not args.no_write)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
