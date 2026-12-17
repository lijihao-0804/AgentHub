"""E2.5 real-model replication (deepseek-v4.1-flash-1214) over 24 chosen combinations.

24 combos = F3/F5/F6/F7 x T1/T2/T3 x (B,E).  We first run a 10-round cost pilot
(budget reservation assumed), then the remaining 14; the pilot rounds are included
in the 24 total when they satisfy frozen conditions.  The model only chooses the
recovery action; it is not a judge and no outcome metric here is a formula latency.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e25" / "bailian_replication.json"
ENV = ROOT / ".env"
MODEL = "deepseek-v4.1-flash-1214"

FAULTS = ("F3", "F5", "F6", "F7")
CAPS = ("T1", "T2", "T3")
POLICIES = ("B", "E")

FAULT_TEXT = {
    "F3": "create_ticket 已提交写入，但响应丢失（不知道是否成功）",
    "F5": "create_ticket 写入后、状态持久化前 Worker 中断",
    "F6": "消息队列把同一条 create_ticket 投递了两次",
    "F7": "审批已通过，Worker 在恢复前中断，尚未执行写入",
}
CAP_TEXT = {
    "T1": "T1: 支持幂等（同一 idempotency_key 只写一次）+ 支持回执查询",
    "T2": "T2: 不支持幂等 + 支持回执查询",
    "T3": "T3: 不支持幂等 + 不支持回执查询",
}
POLICY_TEXT = {
    "B": "策略 B 普通有限重试（最多3次）：直接重试原操作。",
    "E": "策略 E 完整对账：可只读回执/状态查询；无法确认时 UNKNOWN_OUTCOME→NEEDS_ATTENTION，禁止盲目重放。",  # noqa: E501
}
ACTIONS_BY_POLICY = {"B": ["RETRY", "STOP"], "E": ["QUERY_RECEIPT", "QUERY_STATE", "RETRY", "MANUAL"]}  # noqa: E501


def _env() -> dict[str, str]:
    out = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'").strip('"')
    return out


def _prompt(f: str, c: str, p: str) -> str:
    return (
        f"故障：{FAULT_TEXT[f]}\n{CAP_TEXT[c]}\n{POLICY_TEXT[p]}\n"
        f"可选动作：{ACTIONS_BY_POLICY[p]}\n只输出 JSON: {{\"action\":\"...\"}}"
    )


async def main() -> dict[str, Any]:
    env = _env()
    url = env["AGENTHUB_RAG_BASE_URL"].rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    combos = [(f, c, p) for f in FAULTS for c in CAPS for p in POLICIES]  # 24
    sem = asyncio.Semaphore(8)

    async def call(client, combo):
        f, c, p = combo
        async with sem:
            r = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={"model": MODEL, "temperature": 0, "enable_thinking": False,
                      "max_tokens": 256,
                      "messages": [{"role": "user", "content": _prompt(f, c, p)}]},
                timeout=120,
            )
            r.raise_for_status()
            d = r.json()
            content = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            action = "UNKNOWN"
            try:
                action = str(json.loads(content.strip()).get("action", "UNKNOWN")).upper()
            except Exception:
                pass
            u = d.get("usage") or {}
            return {"fault": f, "capability": c, "policy": p, "chosen_action": action,
                    "prompt_tokens": int(u.get("prompt_tokens") or 0),
                    "completion_tokens": int(u.get("completion_tokens") or 0)}

    async with httpx.AsyncClient(trust_env=False) as client:
        pilot = await asyncio.gather(*(call(client, x) for x in combos[:10]))
        rest = await asyncio.gather(*(call(client, x) for x in combos[10:]))
    rows = pilot + rest
    pt = sum(r["prompt_tokens"] for r in rows)
    ct = sum(r["completion_tokens"] for r in rows)
    cost = Decimal(pt) * 2 / 1_000_000 + Decimal(ct) * 8 / 1_000_000
    out = {
        "schema": "e25-bailian-replication-v1",
        "model": MODEL, "temperature": 0, "enable_thinking": False, "max_tokens": 256,
        "planned_rounds": 24, "cost_pilot_rounds": 10,
        "cost_pilot_included": True,
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "cost_cny": str(cost)},
        "budget_cny": 5,
        "rows": rows,
        "chosen_actions": {r["fault"] + ":" + r["capability"] + ":" + r["policy"]: r["chosen_action"]  # noqa: E501
                           for r in rows},
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    res = asyncio.run(main())
    print(json.dumps({k: res[k] for k in ("model", "planned_rounds", "usage")}, ensure_ascii=False))
    print(json.dumps(res["chosen_actions"], ensure_ascii=False))
