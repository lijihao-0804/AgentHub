"""E4 end-to-end answer-generation pilot (20 questions x existing structured5 messages).

A small pilot to test the answer-generation path only; NOT the formal R0-R4 arms.
Uses the frozen confirmation-prepared-1 messages (structured5 arm) and scores with
the existing consumer_answer_metrics.answer_metrics (EM / token F1).
"""

from __future__ import annotations

import asyncio
import json
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.public_rag.consumer_answer_metrics import answer_metrics

ROOT = Path(__file__).resolve().parents[3]
PREP = (ROOT / "benchmarks" / "public_rag" / "results" / "consumer-rag-20261023"
        / "confirmation-prepared-1" / "prepared.jsonl")
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e4" / "answer_generation_pilot.json"
ENV = ROOT / ".env"
MODEL = "deepseek-v4.1-flash-1017"
N = 20


def _env() -> dict[str, str]:
    out = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'").strip('"')
    return out


async def main() -> dict[str, Any]:
    all_rows = [json.loads(x) for x in PREP.read_text(encoding="utf-8").splitlines()]
    rows = random.Random(20261217).sample(all_rows, N)
    env = _env()
    url = env["AGENTHUB_RAG_BASE_URL"].rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    sem = asyncio.Semaphore(8)
    results = []

    async def one(client, rec):
        async with sem:
            msgs = rec["arms"]["structured5"]["messages"]
            resp = await client.post(url, headers={"Authorization": f"Bearer {key}"},
                                     json={"model": MODEL, "temperature": 0,
                                           "enable_thinking": False, "max_tokens": 256,
                                           "messages": msgs}, timeout=120)
            resp.raise_for_status()
            data = resp.json()
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            pred = ""
            try:
                parsed = json.loads(content)
                pred = str(parsed.get("answer", ""))
            except Exception:
                pred = ""
            m = answer_metrics(pred, rec["answers"])
            u = data.get("usage") or {}
            return {"query_id": rec["query_id"], "prediction": pred[:200],
                    "exact_match": m["exact_match"], "token_f1": m["token_f1"],
                    "prompt_tokens": int(u.get("prompt_tokens") or 0),
                    "completion_tokens": int(u.get("completion_tokens") or 0)}

    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*(one(client, r) for r in rows))

    n = len(results)
    pt = sum(r["prompt_tokens"] for r in results)
    ct = sum(r["completion_tokens"] for r in results)
    out = {"n": n, "arm": "structured5", "model": MODEL,
           "exact_match": round(sum(r["exact_match"] for r in results) / n, 4),
           "token_f1": round(sum(r["token_f1"] for r in results) / n, 4),
           "valid_json_fraction": round(sum(1 for r in results if r["prediction"]) / n, 4),
           "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                     "cost_cny": str(Decimal(pt) * 2 / 1000000 + Decimal(ct) * 8 / 1000000)}}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"summary": out, "rows": results}, ensure_ascii=False,
                              indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
