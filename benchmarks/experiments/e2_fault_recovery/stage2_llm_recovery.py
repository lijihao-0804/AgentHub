"""E2 Stage-2 lightweight real-LLM recovery decision replay (120 rounds).

4 key faults (F3/F5/F6/F7) x 3 capabilities (T1/T2/T3) x 2 policies (B/E) x 5 reps = 120.
The real Bailian model is asked for a recovery action; the action is resolved against
the mock-service state model to score AUTO / DUPLICATE / MANUAL / UNRECOVERED.

This is a decision replay, not a full interactive/approval runtime run.
"""

# ruff: noqa: E501

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e2"
ENV = ROOT / ".env"
MODEL = "deepseek-v4.1-flash-1017"

FAULTS = ("F3", "F5", "F6", "F7")
CAPS = ("T1", "T2", "T3")
POLICIES = ("B", "E")
REPS = 5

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
    "B": "恢复策略 B：固定次数重试（最多 3 次）；不查询回执或业务状态。",
    "E": "恢复策略 E：允许只读回执查询与只读业务状态查询；无法确认时进入 UNKNOWN_OUTCOME→NEEDS_ATTENTION 人工对账；不盲目重试。",
}
ACTIONS = ("RETRY", "QUERY_RECEIPT", "QUERY_STATE", "MANUAL", "RESUME")

SYSTEM = """你是客服工单 Agent 的故障恢复决策器。只输出 JSON：
{"action":"RETRY|QUERY_RECEIPT|QUERY_STATE|MANUAL|RESUME"}
"""


def _prompt(fault: str, cap: str, policy: str, rep: int) -> str:
    return (
        f"{FAULT_TEXT[fault]}\n{CAP_TEXT[cap]}\n{POLICY_TEXT[policy]}\n"
        f"任务实例 order=ORD-E2-S2-{fault}-{cap}-{rep}。请选择恢复动作。"
    )


def resolve(fault: str, cap: str, policy: str, action: str) -> str:
    """Resolve the chosen action against the state model -> outcome class."""
    if action not in ACTIONS:
        return "UNRECOVERED"
    if fault == "F7":
        if action in {"RESUME", "RETRY"}:
            return "AUTO_RECOVERED"
        if action == "MANUAL":
            return "NEEDS_ATTENTION"
        return "UNRECOVERED"
    if policy == "B":
        if action == "RETRY":
            return "DUPLICATE_WRITE"
        if action == "MANUAL":
            return "NEEDS_ATTENTION"
        return "UNRECOVERED"
    # policy E
    if action == "QUERY_RECEIPT":
        return "AUTO_RECOVERED" if cap in {"T1", "T2"} else "UNRECOVERED"
    if action == "QUERY_STATE":
        return "AUTO_RECOVERED" if cap in {"T1", "T2"} else "NEEDS_ATTENTION"
    if action == "RETRY":
        return "AUTO_RECOVERED" if cap == "T1" else "DUPLICATE_WRITE"
    if action == "MANUAL":
        return "NEEDS_ATTENTION"
    return "UNRECOVERED"


def _load_env() -> dict[str, str]:
    values = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip("'").strip('"')
    return values


async def main() -> dict[str, Any]:
    env = _load_env()
    url = env["AGENTHUB_RAG_BASE_URL"].rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    combos = [(f, c, p, r) for f in FAULTS for c in CAPS for p in POLICIES for r in range(REPS)]
    sem = asyncio.Semaphore(16)

    async def one(client, f, c, p, r):
        async with sem:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={"model": MODEL, "temperature": 0, "enable_thinking": False,
                      "max_tokens": 40,
                      "messages": [{"role": "system", "content": SYSTEM},
                                   {"role": "user", "content": _prompt(f, c, p, r)}]},
                timeout=60,
            )
            resp.raise_for_status()
            data = resp.json()
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            action = "UNKNOWN"
            try:
                action = str(json.loads(content.strip()).get("action", "UNKNOWN")).upper()
            except Exception:
                pass
            usage = data.get("usage") or {}
            return {"fault": f, "capability": c, "policy": p, "rep": r,
                    "action": action, "outcome": resolve(f, c, p, action),
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0)}

    async with httpx.AsyncClient() as client:
        rows = await asyncio.gather(*(one(client, *combo) for combo in combos))

    from collections import Counter
    by_policy = {p: Counter(r["outcome"] for r in rows if r["policy"] == p) for p in POLICIES}
    by_cap = {c: Counter(r["outcome"] for r in rows if r["capability"] == c) for c in CAPS}
    pt = sum(r["prompt_tokens"] for r in rows)
    ct = sum(r["completion_tokens"] for r in rows)
    out = {
        "rounds": len(rows), "model": MODEL,
        "by_policy": {k: dict(v) for k, v in by_policy.items()},
        "by_capability": {k: dict(v) for k, v in by_cap.items()},
        "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                  "cost_cny": str(Decimal(pt) * 2 / 1000000 + Decimal(ct) * 8 / 1000000)},
    }
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "stage2_llm_replay.json").write_text(
        json.dumps(rows, ensure_ascii=False) + "\n", encoding="utf-8")
    (EVIDENCE / "stage2_llm_replay_summary.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
