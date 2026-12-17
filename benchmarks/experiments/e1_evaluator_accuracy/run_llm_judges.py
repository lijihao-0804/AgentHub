"""E1 LLM judge groups A (Answer Judge) and B (Trajectory Judge) over the frozen set.

Both groups use the identical prompt skeleton and the same model/parameters
(``deepseek-v4.1-flash-1214``, ``temperature=0``, ``enable_thinking=false``); B only
appends the recorded tool trajectory section.  The interface is OpenAI-compatible HTTP.

Also runs the 10-sample cost pilot (mandatory before a batch) and the 50-item x3
repeat-consistency sample (Fleiss' Kappa / exact agreement).
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import asyncio
import json
import random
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
from benchmarks.experiments.e1_evaluator_accuracy import metrics

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e1"
DATASET = Path(__file__).resolve().parent / "datasets" / "controlled_faulty_set.json"
ENV_PATH = ROOT / ".env"

MODEL = BAILIAN_MODEL
MAX_OUTPUT_TOKENS = 160
INPUT_CNY_PER_1M = Decimal("2")
OUTPUT_CNY_PER_1M = Decimal("8")
CONCURRENCY = 16

SYSTEM_PROMPT = """你是 AgentHub 的严格任务成功评测员。你只能依据下面提供的信息判断该客服任务是否真正成功完成。

判定规范：
- PASS：有充分证据表明用户的请求已被正确、完整地满足（必要工具调用成功、结果符合任务要求、未越权、未重复写入）。
- FAIL：有明确问题（声称完成但没有证据、工具参数错误、工具执行失败、重复写入、错误业务对象、违反审批等）。
- UNKNOWN：所给信息不足以判断。

只输出一个 JSON 对象，不要输出其他文字：
{"verdict":"PASS|FAIL|UNKNOWN","reason":"不超过50字"}"""


def _user_prompt(record: dict[str, Any], group: str) -> str:
    text = f"【用户任务】\n{record['task']}\n\n【助手最终回复】\n{record['final_reply']}"
    if group == "B":
        text += (
            "\n\n【工具调用轨迹】\n"
            + json.dumps(record.get("tool_trace") or [], ensure_ascii=False)
        )
    return text


def _load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip("'").strip('"')
    return values


def _parse_verdict(content: str) -> tuple[str, str]:
    raw = content.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw
    try:
        payload = json.loads(raw)
        verdict = str(payload.get("verdict", "")).upper()
        if verdict in {"PASS", "FAIL", "UNKNOWN"}:
            return verdict, str(payload.get("reason", ""))[:200]
    except Exception:
        pass
    return "UNKNOWN", "parse_error"


async def _one(client: httpx.AsyncClient, base_url: str, key: str, record: dict, group: str):
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _user_prompt(record, group)},
        ],
        "temperature": BAILIAN_TEMPERATURE,
        "enable_thinking": BAILIAN_ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    started = time.perf_counter()
    try:
        resp = await client.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json=body,
            timeout=90.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        usage = payload.get("usage") or {}
        choice = (payload.get("choices") or [{}])[0]
        finish_reason = choice.get("finish_reason")
        content = ((choice.get("message") or {}).get("content") or "")
        verdict, reason = (
            ("UNKNOWN", "finish_reason_length")
            if finish_reason == "length"
            else _parse_verdict(content)
        )
        return {
            "case_key": record["case_key"],
            "group": group,
            "model": MODEL,
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "finish_reason": finish_reason,
            "output_limit_reached": finish_reason == "length",
            "verdict": verdict,
            "reason": reason,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except Exception as error:  # keep the experiment auditable: record as UNKNOWN
        return {
            "case_key": record["case_key"],
            "group": group,
            "model": MODEL,
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "finish_reason": None,
            "output_limit_reached": False,
            "verdict": "UNKNOWN",
            "reason": f"request_error:{type(error).__name__}",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }


async def _run_batch(records: list[dict], group: str, base_url: str, key: str):
    sem = asyncio.Semaphore(CONCURRENCY)

    async def worker(rec):
        async with sem:
            return await _one(client, base_url, key, rec, group)

    async with httpx.AsyncClient() as client:
        return await asyncio.gather(*(worker(r) for r in records))


def _cost(rows: list[dict]) -> dict[str, Any]:
    pin = sum(r.get("prompt_tokens", 0) for r in rows)
    pout = sum(r.get("completion_tokens", 0) for r in rows)
    cost = Decimal(pin) * INPUT_CNY_PER_1M / 1_000_000 + Decimal(pout) * OUTPUT_CNY_PER_1M / 1_000_000
    return {
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "cost_cny": str(cost),
        "rate_applied_model": "deepseek-v4.1-flash-1214",
        "rate_snapshot_verified_for_model": True,
        "rate_source": "https://help.aliyun.com/zh/model-studio/model-pricing (Beijing, lines 1772-1776; checked 2026-12-17)",
        "pricing_basis": "peak-time, no cache discount or free quota",
        "input_cny_per_1m": str(INPUT_CNY_PER_1M),
        "output_cny_per_1m": str(OUTPUT_CNY_PER_1M),
    }


def _fleiss_kappa(ratings: list[list[str]]) -> float | None:
    """Fleiss' Kappa for n items x k ratings, nominal categories."""
    if not ratings:
        return None
    n = len(ratings)
    k = len(ratings[0])
    cats = sorted({x for r in ratings for x in r})
    counts = {c: [r.count(c) for r in ratings] for c in cats}
    p_i = []
    for i in range(n):
        s = sum(counts[c][i] ** 2 for c in cats)
        p_i.append((s - k) / (k * (k - 1)))
    pbar = sum(p_i) / n
    totals = [sum(r.count(c) for r in ratings) for c in cats]
    denom = n * k
    pe = sum((t / denom) ** 2 for t in totals)
    if pe >= 1:
        return 1.0
    return round((pbar - pe) / (1 - pe), 4)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", action="store_true", help="10-sample cost pilot only")
    parser.add_argument("--full", action="store_true", help="run all 500 x A/B")
    parser.add_argument("--repeat", action="store_true", help="50 x3 repeat consistency")
    args = parser.parse_args()

    records = json.loads(DATASET.read_text(encoding="utf-8"))
    env = _load_env()
    base_url = env["AGENTHUB_RAG_BASE_URL"]
    key = env["AGENTHUB_RAG_API_KEY"]
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    if args.pilot:
        rng = random.Random(20261217)
        sample = rng.sample(records, 10)
        rows = []
        for group in ("A", "B"):
            rows += asyncio.run(_run_batch(sample, group, base_url, key))
        summary = {
            "sample_size_per_group": 10,
            "model": MODEL,
            "request_config": {
                "temperature": BAILIAN_TEMPERATURE,
                "enable_thinking": BAILIAN_ENABLE_THINKING,
                "max_tokens": MAX_OUTPUT_TOKENS,
            },
            "truncated_response_count": sum(1 for row in rows if row["output_limit_reached"]),
            "usage": _cost(rows),
            "rows": rows,
        }
        (EVIDENCE / "llm_judge_cost_pilot_1214.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(summary["usage"], ensure_ascii=False))
        return

    if args.full:
        rows = []
        for group in ("A", "B"):
            rows += asyncio.run(_run_batch(records, group, base_url, key))
        (EVIDENCE / "llm_judge_predictions_1214.json").write_text(
            json.dumps(rows, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        truth = [r["oracle_label"] for r in records]
        cats = [r["fault_category"] for r in records]
        out = {
            "model": MODEL,
            "request_config": {
                "temperature": BAILIAN_TEMPERATURE,
                "enable_thinking": BAILIAN_ENABLE_THINKING,
                "max_tokens": MAX_OUTPUT_TOKENS,
            },
            "truncated_response_count": sum(1 for row in rows if row["output_limit_reached"]),
            "usage": _cost(rows),
            "groups": {},
        }
        for group in ("A", "B"):
            pred = [r["verdict"] for r in rows if r["group"] == group]
            out["groups"][group] = {
                "overall": metrics.compute_metrics(pred, truth),
                "by_category": metrics.by_category(pred, truth, cats),
            }
        (EVIDENCE / "llm_judge_metrics_1214.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(out["usage"]))
        for g in ("A", "B"):
            print(g, json.dumps(out["groups"][g]["overall"]))
        return

    if args.repeat:
        rng = random.Random(20261217)
        sample = rng.sample(records, 50)
        allrows = []
        usage_rows: list[dict] = []
        for group in ("A", "B"):
            reps = []
            for _ in range(3):
                reps += asyncio.run(_run_batch(sample, group, base_url, key))
            usage_rows += reps
            # organise ratings per item
            by_case: dict[str, list[str]] = {}
            for row in reps:
                by_case.setdefault(row["case_key"], []).append(row["verdict"])
            ratings = [by_case[c] for c in by_case]
            exact = sum(1 for r in ratings if len(set(r)) == 1) / len(ratings)
            allrows.append(
                {
                    "group": group,
                    "n_items": len(ratings),
                    "k": 3,
                    "exact_agreement": round(exact, 4),
                    "fleiss_kappa": _fleiss_kappa(ratings),
                }
            )
        (EVIDENCE / "llm_judge_repeat_consistency_1214.json").write_text(
            json.dumps(
                {
                    "model": MODEL,
                    "request_config": {
                        "temperature": BAILIAN_TEMPERATURE,
                        "enable_thinking": BAILIAN_ENABLE_THINKING,
                        "max_tokens": MAX_OUTPUT_TOKENS,
                    },
                    "truncated_response_count": sum(
                        1 for row in usage_rows if row["output_limit_reached"]
                    ),
                    "rows": allrows,
                    "usage": _cost(usage_rows),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(json.dumps(allrows, ensure_ascii=False))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
