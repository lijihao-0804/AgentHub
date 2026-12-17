"""E4 1214 answer-generation pilot on frozen structured5 messages.

A small pilot to test the answer-generation path only; NOT the formal R0-R4 arms.
Uses the frozen confirmation-prepared-1 messages (structured5 arm) and scores with
the existing consumer_answer_metrics.answer_metrics (EM / token F1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.e4_rag_e2e.protocol import GENERATION_CONFIG
from benchmarks.public_rag.consumer_answer_metrics import answer_metrics
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

ROOT = Path(__file__).resolve().parents[3]
PREP = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
        / "confirmation-prepared-1" / "prepared.jsonl")
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e4" / "answer_generation_pilot_1214.json"
ENV = ROOT / ".env"
MAX_PILOT_ITEMS = 10


def _env() -> dict[str, str]:
    out = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'").strip('"')
    return out


async def main(items: int = MAX_PILOT_ITEMS) -> dict[str, Any]:
    if not 1 <= items <= MAX_PILOT_ITEMS:
        raise ValueError(f"The 1214 path pilot requires 1–{MAX_PILOT_ITEMS} items.")
    if OUT.exists():
        raise FileExistsError("A 1214 pilot artifact already exists.")
    all_rows = [json.loads(x) for x in PREP.read_text(encoding="utf-8").splitlines()]
    rows = random.Random(20261217).sample(all_rows, MAX_PILOT_ITEMS)[:items]
    env = _env()
    base_url = env["AGENTHUB_RAG_BASE_URL"]
    if not _is_verified_aliyun_beijing_openai_endpoint(base_url):
        raise ValueError("The 1214 pilot requires the configured Bailian Beijing endpoint.")
    url = base_url.rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    results = []

    async def one(client, rec):
        try:
            msgs = rec["arms"]["structured5"]["messages"]
            resp = await client.post(url, headers={"Authorization": f"Bearer {key}"},
                                     json={**GENERATION_CONFIG, "messages": msgs}, timeout=120)
            resp.raise_for_status()
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            content = (choice.get("message") or {}).get("content") or ""
            finish_reason = choice.get("finish_reason")
            pred = ""
            valid_json = False
            if finish_reason == "stop":
                try:
                    parsed = json.loads(content)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
                    pred = parsed["answer"]
                    valid_json = True
            m = answer_metrics(pred, rec["answers"])
            u = data.get("usage") or {}
            return {"query_id": rec["query_id"],
                    "finish_reason": finish_reason, "valid_json": valid_json,
                    "exact_match": m["exact_match"], "token_f1": m["token_f1"],
                    "prompt_tokens": int(u["prompt_tokens"]),
                    "completion_tokens": int(u["completion_tokens"])}
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            return {"query_id": rec["query_id"], "error_class": type(exc).__name__,
                    "billing_status": "usage_unconfirmed"}

    transport = httpx.AsyncHTTPTransport(retries=0)
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        for row in rows:
            result = await one(client, row)
            results.append(result)
            if result.get("billing_status") == "usage_unconfirmed":
                break

    confirmed = [r for r in results if "billing_status" not in r]
    n = len(confirmed)
    pt = sum(r["prompt_tokens"] for r in confirmed)
    ct = sum(r["completion_tokens"] for r in confirmed)
    out = {"planned": items, "attempted": len(results), "n": n,
           "arm": "structured5", **GENERATION_CONFIG,
           "complete": n == items,
           "exact_match": round(sum(r["exact_match"] for r in confirmed) / n, 4) if n else None,
           "token_f1": round(sum(r["token_f1"] for r in confirmed) / n, 4) if n else None,
           "valid_json_fraction": (
               round(sum(r["valid_json"] for r in confirmed) / n, 4) if n else None
           ),
           "truncated_responses": sum(r["finish_reason"] == "length" for r in confirmed),
           "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                     "cost_cny": str(Decimal(pt) * 2 / 1000000 + Decimal(ct) * 8 / 1000000)}}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"summary": out, "rows": results}, ensure_ascii=False,
                              indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--items", type=int, default=MAX_PILOT_ITEMS)
    args = parser.parse_args()
    result = asyncio.run(main(args.items))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["complete"]:
        raise SystemExit(1)
