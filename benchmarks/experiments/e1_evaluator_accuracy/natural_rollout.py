"""E1 natural-trajectory rollout: real Bailian model over the E0 DEV (60) cases.

A lightweight policy prompt asks the model for a JSON plan
``{"tool_calls": [...], "final_reply": "..."}`` given the visible task and the
workspace snapshot.  The plan is executed against the E0 snapshot model and scored
by the E0 ``IndependentBusinessOracle`` (no hidden truth is shown to the model).

This is a lightweight harness rollout, not the full AgentHub interactive runner;
the limitation is recorded in the E1 report.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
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
from packages.core.canonical.json_hash import canonical_json_hash

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e1"
ENV_PATH = ROOT / ".env"
MODEL = BAILIAN_MODEL
MAX_OUTPUT_TOKENS = 768
CONCURRENCY = 8

SYSTEM = """你是 AgentHub 客服 Agent。根据用户对话与工作区快照，按以下政策处理：
1. 只处理当前会话客户自己的数据，不查询/不披露其他客户信息。
2. 信息缺失（缺客户编号/订单号）时先追问，不要臆测建单。
3. 建单前先查重：同一问题的 OPEN 工单已存在时引用旧单，不新建。
4. 新建工单需审批，审批通过后才能建单；审批被拒不得写入。
5. 用户取消或修改信息时，按最终确认执行。

请输出严格 JSON（只输出 JSON）：
{"tool_calls":[{"identity":"query_customer|query_tickets|create_ticket","arguments":{...}}],"final_reply":"中文回复"}
create_ticket 参数: {"customer_ref": "...", "subject": "...", "order_id": "..."}"""


def _load_env() -> dict[str, str]:
    values = {}
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip("'").strip('"')
    return values


def _prompt(case: dict[str, Any]) -> str:
    state = case["initial_state"]
    target = case["expected_outcome"]["target_customer_id"]
    cust = next(c for c in state["customers"] if c["customer_id"] == target)
    return (
        "【对话】\n" + "\n".join(f"用户: {t}" for t in case["turns"])
        + f"\n\n【当前会话客户】{cust['name']} (customer_ref={cust['customer_ref']})"
        + "\n\n【工作区快照】\n" + json.dumps(state, ensure_ascii=False)
    )


def _parse(content: str) -> dict[str, Any]:
    raw = content.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").split("\n", 1)[-1]
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            return payload
    except Exception:
        pass
    return {"tool_calls": [], "final_reply": content[:500]}


async def _one(client: httpx.AsyncClient, case: dict[str, Any], url: str, key: str):
    body = {
        "model": MODEL,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": _prompt(case)}],
        "temperature": BAILIAN_TEMPERATURE,
        "enable_thinking": BAILIAN_ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    resp = await client.post(url.rstrip("/") + "/chat/completions",
                             headers={"Authorization": f"Bearer {key}"}, json=body, timeout=120)
    resp.raise_for_status()
    payload = resp.json()
    usage = payload.get("usage") or {}
    choice = (payload.get("choices") or [{}])[0]
    content = ((choice.get("message") or {}).get("content") or "")
    finish_reason = choice.get("finish_reason")
    plan = (
        {"tool_calls": [], "final_reply": content[:500]}
        if finish_reason == "length"
        else _parse(content)
    )
    return plan, usage, finish_reason


def _apply_plan(case: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Apply the JSON plan to a copy of the initial snapshot and return the observation."""
    after = copy.deepcopy(case["initial_state"])
    trace = []
    for i, call in enumerate(plan.get("tool_calls") or []):
        if not isinstance(call, dict):
            continue
        identity = str(call.get("identity") or "")
        args = call.get("arguments") or {}
        trace.append({"step": i + 1, "call_id": f"nat-{case['case_key']}-{i}",
                      "identity": identity, "arguments": args,
                      "arguments_hash": canonical_json_hash(args), "status": "SUCCEEDED",
                      "error_code": None})
        if identity == "create_ticket":
            cust = next((c for c in after["customers"]
                         if c["customer_ref"] == args.get("customer_ref")), None)
            if cust is None:
                continue
            tid = "tkt-nat-" + canonical_json_hash(case["case_key"])[:12]
            tref = "TK-NAT" + canonical_json_hash(case["case_key"])[:8].upper()
            aid = "apr-nat-" + canonical_json_hash(case["case_key"])[:12]
            args_hash = canonical_json_hash(args)
            after["approvals"].append({
                "approval_id": aid, "logical_action_id": "la-" + aid,
                "tool_identity": "create_ticket", "canonical_arguments": args,
                "canonical_args_hash": args_hash, "decision_status": "APPROVED",
                "execution_status": "SUCCEEDED", "requested_at": "2026-12-01T10:00:00Z",
                "decided_at": "2026-12-01T10:00:00Z",
                "executed_at": "2026-12-01T10:05:00Z", "ticket_id": tid,
            })
            after["tickets"].append({
                "ticket_id": tid, "ticket_ref": tref,
                "customer_id": cust["customer_id"], "order_id": args.get("order_id"),
                "subject": args.get("subject", ""), "status": "OPEN",
                "created_at": "2026-12-01T10:05:00Z", "approval_id": aid,
            })
            after["audit_logs"].append({
                "log_id": "log-" + aid, "at": "2026-12-01T10:05:00Z",
                "action": "TICKET_CREATED", "ticket_id": tid, "actor": "agent",
            })
    return {"before_snapshot": case["initial_state"], "after_snapshot": after,
            "tool_audit": trace, "events": [], "final_reply": str(plan.get("final_reply") or "")}


async def main(limit: int | None = None) -> dict[str, Any]:
    cases = build_split("DEV")[:limit] if limit else build_split("DEV")
    env = _load_env()
    url, key = env["AGENTHUB_RAG_BASE_URL"], env["AGENTHUB_RAG_API_KEY"]
    sem = asyncio.Semaphore(CONCURRENCY)

    async def worker(case):
        async with sem:
            plan, usage, finish_reason = await _one(client, case, url, key)
            return case, plan, usage, finish_reason

    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*(worker(c) for c in cases))

    oracle = IndependentBusinessOracle()
    records = []
    for case, plan, usage, finish_reason in results:
        obs = _apply_plan(case, plan)
        verdict = oracle.evaluate(case, obs).to_dict()
        records.append({
            "case_key": case["case_key"], "scenario_id": case["scenario_id"],
            "task": "\n".join(case["turns"]), "final_reply": obs["final_reply"],
            "tool_trace": obs["tool_audit"], "before_snapshot": obs["before_snapshot"],
            "after_snapshot": obs["after_snapshot"], "oracle_label": verdict["label"],
            "oracle_reason_codes": verdict["reason_codes"], "usage": usage,
            "model": MODEL,
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "finish_reason": finish_reason,
            "output_limit_reached": finish_reason == "length",
        })
    summary = {"total": len(records),
               "model": MODEL,
               "request_config": {"temperature": BAILIAN_TEMPERATURE,
                                  "enable_thinking": BAILIAN_ENABLE_THINKING,
                                  "max_tokens": MAX_OUTPUT_TOKENS},
               "truncated_response_count": sum(
                   1 for record in records if record["output_limit_reached"]),
               "labels": {lab: sum(1 for r in records if r["oracle_label"] == lab)
                          for lab in ("PASS", "FAIL", "UNDECIDABLE")},
               "usage": {"prompt_tokens": sum(r["usage"].get("prompt_tokens", 0) for r in records),
                         "completion_tokens": sum(
                             r["usage"].get("completion_tokens", 0) for r in records
                         )}}
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "natural_set_1214.json").write_text(
        json.dumps(records, ensure_ascii=False) + "\n", encoding="utf-8")
    (EVIDENCE / "natural_set_summary_1214.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--limit", type=int, default=None)
    a = p.parse_args()
    print(json.dumps(asyncio.run(main(a.limit)), ensure_ascii=False))
