"""E3a lightweight DEV screening (non-official): B1/B2 prompt-contract candidates.

Uses the same lightweight harness as `e1_evaluator_accuracy.natural_rollout`
(E0 DEV 60, scored by E0 IndependentBusinessOracle). Every arm, including B0,
uses the same current Bailian settings and the same DEV cases.

This is a screening aid only, not the official E3a run (official protocol needs the
full interactive runtime, DEV-60 x 3 repetitions, and the frozen manifest).
"""

# ruff: noqa: E501

from __future__ import annotations

import asyncio
import json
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
from benchmarks.experiments.e0_support_oracle.oracle import IndependentBusinessOracle
from benchmarks.experiments.e1_evaluator_accuracy import natural_rollout as nr

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e3"
SCREEN_OUTPUT_TOKENS = 768

B1_SUFFIX = """

【工具契约（强化版）】
工具与参数：
- query_customer(customer_ref)：查客户基本信息
- query_tickets(customer_ref)：查该客户工单（含同题 OPEN 工单）
- create_ticket(customer_ref, subject, order_id)：创建工单；subject 需包含产品与故障现象，order_id 必须等于用户给出的订单号
【必须】你只有这一轮机会；若按政策需要新建工单，请在本轮 tool_calls 中直接包含 create_ticket 调用，不要只回复“正在核实”。
"""


def _b2_suffix(case: dict[str, Any]) -> str:
    return (
        "\n\n【结构化任务状态】\n" + json.dumps({
            "user_messages": case["turns"],
            "latest_user_message": case["turns"][-1],
            "approval_status": "UNOBSERVED",
        }, ensure_ascii=False)
    )


async def _run(candidate: str) -> dict[str, Any]:
    cases = build_split("DEV")
    env = nr._load_env()
    url = env["AGENTHUB_RAG_BASE_URL"].rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    sem = asyncio.Semaphore(8)

    async def one(client, case):
        async with sem:
            suffix = {"B0": "", "B1": B1_SUFFIX, "B2": _b2_suffix(case)}[candidate]
            system = nr.SYSTEM + suffix
            resp = await client.post(
                url, headers={"Authorization": f"Bearer {key}"},
                json={"model": BAILIAN_MODEL, "temperature": BAILIAN_TEMPERATURE,
                      "enable_thinking": BAILIAN_ENABLE_THINKING, "max_tokens": SCREEN_OUTPUT_TOKENS,
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": nr._prompt(case)}]},
                timeout=120,
            )
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage") or {}
            choice = (data.get("choices") or [{}])[0]
            finish_reason = choice.get("finish_reason")
            content = (choice.get("message") or {}).get("content") or ""
            return case, nr._parse(content), usage, finish_reason

    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*(one(client, c) for c in cases))

    oracle = IndependentBusinessOracle()
    rows = []
    for case, plan, usage, finish_reason in results:
        if finish_reason == "stop":
            obs = nr._apply_plan(case, plan)
            verdict = oracle.evaluate(case, obs).to_dict()
        else:
            verdict = {"label": "UNDECIDABLE", "reason_codes": ["INCOMPLETE_MODEL_OUTPUT"]}
        rows.append({"case_key": case["case_key"], "scenario_id": case["scenario_id"],
                     "oracle_label": verdict["label"], "reason_codes": verdict["reason_codes"],
                     "usage": usage, "finish_reason": finish_reason})
    out = {"candidate": candidate, "total": len(rows),
           "labels": {lab: sum(1 for r in rows if r["oracle_label"] == lab)
                      for lab in ("PASS", "FAIL", "UNDECIDABLE")},
           "usage": {"prompt_tokens": sum(r["usage"].get("prompt_tokens", 0) for r in rows),
                     "completion_tokens": sum(r["usage"].get("completion_tokens", 0) for r in rows)}}
    out["usage"]["cost_cny"] = str(
        Decimal(out["usage"]["prompt_tokens"]) * 2 / 1000000
        + Decimal(out["usage"]["completion_tokens"]) * 8 / 1000000
    )
    return {"summary": out, "rows": rows}


def main() -> dict[str, Any]:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    out = {"model": BAILIAN_MODEL, "temperature": BAILIAN_TEMPERATURE,
           "enable_thinking": BAILIAN_ENABLE_THINKING, "max_tokens": SCREEN_OUTPUT_TOKENS,
           "candidates": {}}
    for candidate in ("B0", "B1", "B2"):
        res = asyncio.run(_run(candidate))
        out["candidates"][candidate] = res["summary"]
        (EVIDENCE / f"lightweight_dev_{candidate}_1214.json").write_text(
            json.dumps(res["rows"], ensure_ascii=False) + "\n", encoding="utf-8")
    (EVIDENCE / "lightweight_dev_screen_1214.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
