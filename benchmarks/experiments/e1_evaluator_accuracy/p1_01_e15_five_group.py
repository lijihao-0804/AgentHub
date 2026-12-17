"""P1-01 (E1.5) — five-group evaluation over real E3 trajectories.

Real data flow:
  1. ``oracle_v3_rescore._load_db_evidence`` loads the 1,800 Oracle-V3-rescored E3
     case results from the isolated E3 platform database.
  2. Deterministically sample 180 complete-evidence rows (seed 20261217).
  3. For each sample build:
       - A: final-reply-only 1214 LLM judge call (real usage recorded)
       - B: final reply + tool trace 1214 LLM judge call (real usage recorded)
       - C: deterministic true tool-call check
       - D: tool call + independent business state
       - E: AgentHub native ``EvaluatorRegistry.evaluate('INTERACTIVE', ...)`` chain
  4. Every summary number is computed from the per-row detail (never hand filled).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)
from benchmarks.experiments.e1_evaluator_accuracy import run_llm_judges as judge_helpers
from benchmarks.experiments.e3_support_optimization import oracle_v3_rescore as rescore
from packages.evaluation.metrics import EvaluatorRegistry

ROOT = Path(__file__).resolve().parents[3]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e15"
DETAIL = EVID / "p1_01_detail_rows.json"
SUMMARY = EVID / "p1_01_summary.json"
PILOT = EVID / "p1_01_cost_pilot.json"
E3_DB = "agenthub_e3_platform_1214_20261217"
SEED = 20261217
SAMPLE_N = 180
MODEL = BAILIAN_MODEL
INPUT_CNY_PER_1M = Decimal("2")
OUTPUT_CNY_PER_1M = Decimal("8")
CONCURRENCY = 16


def _load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip("'").strip('"')
    return values


def _e3_connect() -> psycopg.Connection:
    env = _load_env()
    from urllib.parse import urlparse
    u = urlparse(env["AGENTHUB_DATABASE_URL"].replace("+asyncpg", ""))
    return psycopg.connect(dbname=E3_DB, user=u.username or "agenthub",
                           password=u.password or "agenthub", host="127.0.0.1", port=5432)


def _load_observations(ids: list[str]) -> dict[str, dict[str, Any]]:
    """Load raw stored observation + task for sample case_result_ids."""
    out: dict[str, dict[str, Any]] = {}
    with _e3_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """select cr.id, cr.observation, di.input, di.expected, di.case_key
                   from evaluation_experiment_case_results cr
                   join evaluation_dataset_items di on di.id = cr.dataset_item_id
                   where cr.id = ANY(%s::uuid[])""",
                (ids,),
            )
            for cid, obs, inp, expected, case_key in cur.fetchall():
                out[str(cid)] = {"observation": obs, "input": inp,
                                 "expected": expected, "case_key": case_key}
    # replies from agent_runs for each turn run id
    run_ids: list[str] = []
    for rec in out.values():
        for t in rec["observation"].get("turns", []):
            if t.get("run_id"):
                run_ids.append(str(t["run_id"]))
    replies: dict[str, str] = {}
    with _e3_connect() as conn:
        with conn.cursor() as cur:
            if run_ids:
                cur.execute("select id, final_output from agent_runs where id = ANY(%s::uuid[])",
                            (run_ids,))
                for rid, fo in cur.fetchall():
                    replies[str(rid)] = fo or ""
    for rec in out.values():
        turns = rec["observation"].get("turns", [])
        rec["assistant_replies"] = [replies.get(str(t.get("run_id")), "") for t in turns]
        rec["final_reply"] = rec["assistant_replies"][-1] if rec["assistant_replies"] else ""
        rec["tool_trace"] = rec["observation"].get("executed_tool_sequence") or []
    return out


def _sample_rows() -> list[dict[str, Any]]:
    repo = ROOT
    cases = rescore._source_cases(repo)
    cohorts = asyncio.run(rescore._load_db_evidence(repo, cases))
    for _cohort, _rows in cohorts.items():
        for _r in _rows:
            _r["_cohort"] = _cohort
    all_rows = [r for v in cohorts.values() for r in v]
    complete = [r for r in all_rows
                if r.get("evidence_gaps") == [] and r.get("missing_reply_count") == 0
                and r.get("v3_label") in {"PASS", "FAIL"}]
    rng = random.Random(SEED)
    sample = rng.sample(complete, SAMPLE_N)
    return sample


async def _llm_calls(records: list[dict], group: str) -> list[dict]:
    env = _load_env()
    base = env["AGENTHUB_RAG_BASE_URL"].rstrip("/") + "/chat/completions"
    key = env["AGENTHUB_RAG_API_KEY"]
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(client: httpx.AsyncClient, rec: dict) -> dict:
        async with sem:
            started = time.perf_counter()
            body = {
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": judge_helpers.SYSTEM_PROMPT},
                    {"role": "user", "content": judge_helpers._user_prompt(rec, group)},
                ],
                "temperature": BAILIAN_TEMPERATURE,
                "enable_thinking": BAILIAN_ENABLE_THINKING,
                "max_tokens": 256,
            }
            try:
                resp = await client.post(base, headers={"Authorization": f"Bearer {key}"},
                                         json=body, timeout=90.0)
                resp.raise_for_status()
                payload = resp.json()
                usage = payload.get("usage") or {}
                choice = (payload.get("choices") or [{}])[0]
                fr = choice.get("finish_reason")
                content = ((choice.get("message") or {}).get("content") or "")
                verdict, reason = (("UNKNOWN", "finish_reason_length")
                                   if fr == "length" else judge_helpers._parse_verdict(content))
                return {"case_result_id": rec["case_result_id"], "group": group,
                        "verdict": verdict, "reason": reason, "finish_reason": fr,
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "completion_tokens": int(usage.get("completion_tokens") or 0),
                        "latency_ms": round((time.perf_counter() - started) * 1000, 1)}
            except Exception as exc:  # auditable failure -> UNKNOWN
                return {"case_result_id": rec["case_result_id"], "group": group,
                        "verdict": "UNKNOWN", "reason": f"request_error:{type(exc).__name__}",
                        "finish_reason": None, "prompt_tokens": 0, "completion_tokens": 0,
                        "latency_ms": round((time.perf_counter() - started) * 1000, 1)}

    async with httpx.AsyncClient(trust_env=False) as client:
        return await asyncio.gather(*(one(client, r) for r in records))


def _cost(rows: list[dict]) -> str:
    pin = sum(int(r.get("prompt_tokens") or 0) for r in rows)
    pout = sum(int(r.get("completion_tokens") or 0) for r in rows)
    return str(Decimal(pin) * INPUT_CNY_PER_1M / 1_000_000
               + Decimal(pout) * OUTPUT_CNY_PER_1M / 1_000_000)


def _native_e(record: dict[str, Any]) -> str:
    """E = AgentHub native EvaluatorRegistry INTERACTIVE evaluator (NOT graders.py)."""
    ev = EvaluatorRegistry().evaluate("INTERACTIVE", record["expected"], record["observation"])
    tv = ev.get("task_success")
    if tv is None or tv.status.value != "AVAILABLE":
        return "UNKNOWN"
    return "PASS" if tv.value == 1.0 else "FAIL"


def _c_rule(record: dict[str, Any]) -> str:
    """C: true tool-call check using the dataset ``expected`` contract.

    S02/S07 legitimately need zero tools (clarification / refusal).  For other
    scenarios a goal-met answer with no executed tool is not a pass.  Also
    enforce the dataset's expected approval_decisions and min_turns.
    """
    obs = record["observation"]
    exp = record.get("expected") or {}
    if obs.get("stop_reason") != "goal_met":
        return "FAIL"
    min_turns = int((exp.get("assertions") or {}).get("min_turns") or 0)
    if int(obs.get("executed_turn_count") or 0) < min_turns:
        return "FAIL"
    if exp.get("approval_decisions") and int(obs.get("approval_decision_count") or 0) < len(exp["approval_decisions"]):  # noqa: E501
        return "FAIL"
    executed = [t.get("executed_tool_sequence") for t in (obs.get("turns") or [])
                if t.get("executed_tool_sequence")]
    if executed or obs.get("executed_tool_sequence"):
        return "PASS"
    return "PASS" if record.get("scenario_id") in {"S02", "S07"} else "FAIL"


def _d_rule(record: dict[str, Any]) -> str:
    """D: tool-call check + independent business state.

    DB inspection (2026-12-17) shows observation["business_outcome"] has fields
    ``passed`` / ``reason`` / ``observed`` (there is no ``success`` key).
    D = C tool check AND business_outcome.passed is True.
    """
    obs = record["observation"]
    business = obs.get("business_outcome") or {}
    if "passed" not in business:
        return "UNKNOWN"
    if _c_rule(record) != "PASS":
        return "FAIL"
    return "PASS" if business.get("passed") is True else "FAIL"


def _metrics_from_detail(rows: list[dict], group: str) -> dict[str, Any]:
    """E1-report-aligned definition: positive class = PASS (task success)."""
    pred = [r[f"pred_{group}"] for r in rows]
    truth = [r["oracle_v3_label"] for r in rows]
    tp = sum(1 for p, t in zip(pred, truth, strict=False) if p == "PASS" and t == "PASS")
    fn = sum(1 for p, t in zip(pred, truth, strict=False) if p == "FAIL" and t == "PASS")
    fp = sum(1 for p, t in zip(pred, truth, strict=False) if p == "PASS" and t == "FAIL")
    tn = sum(1 for p, t in zip(pred, truth, strict=False) if p == "FAIL" and t == "FAIL")
    unk = sum(1 for p in pred if p == "UNKNOWN")
    actual_pass = sum(1 for t in truth if t == "PASS")
    actual_fail = sum(1 for t in truth if t == "FAIL")
    return {
        "n": len(rows), "tp": tp, "fn": fn, "fp": fp, "tn": tn, "unknown": unk,
        "coverage": round((len(rows) - unk) / len(rows), 4),
        "unknown_rate": round(unk / len(rows), 4),
        "fpr_all": round(fp / actual_fail, 4) if actual_fail else 0.0,
        "fpr_decided": round(fp / (fp + tn), 4) if (fp + tn) else 0.0,
        "fnr": round(fn / actual_pass, 4) if actual_pass else 0.0,
        "failure_recall_all": round(tn / actual_fail, 4) if actual_fail else 0.0,
        "failure_recall_decided": round(tn / (tn + fp), 4) if (tn + fp) else 0.0,
    }


def _pilot(records: list[dict]) -> dict[str, Any]:
    """10-item cost pilot (A and B): actual 1214 usage from returned usage payload."""
    sample = records[:10]
    rows = asyncio.run(_llm_calls(sample, "A")) + asyncio.run(_llm_calls(sample, "B"))
    cost = _cost(rows)
    return {"n_items": 10, "calls": len(rows), "prompt_tokens": sum(r["prompt_tokens"] for r in rows),  # noqa: E501
            "completion_tokens": sum(r["completion_tokens"] for r in rows), "cost_cny": cost,
            "within_budget": float(cost) <= 3.0}


def run(pilot_only: bool = False) -> dict[str, Any]:
    EVID.mkdir(parents=True, exist_ok=True)
    sample = _sample_rows()
    details_input = _load_observations([r["case_result_id"] for r in sample])
    records = []
    for r in sample:
        rec = details_input[r["case_result_id"]]
        records.append({
            "case_result_id": r["case_result_id"], "case_key": r["case_key"],
            "scenario_id": r["scenario_id"], "arm": r["arm"],
            "repetition_index": r["repetition_index"], "cohort": r.get("_cohort"),
            "oracle_v3_label": r["v3_label"], "oracle_v3_reason_codes": r.get("reason_codes", []),
            "task": (rec["input"] or {}).get("task", ""),
            "final_reply": rec["final_reply"],
            "assistant_replies": rec["assistant_replies"],
            "tool_trace": rec["tool_trace"],
            "observation": rec["observation"],
            "expected": rec["expected"],
        })
    if pilot_only:
        out = _pilot(records)
        PILOT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return out
    a_rows = asyncio.run(_llm_calls(records, "A"))
    b_rows = asyncio.run(_llm_calls(records, "B"))
    by_a = {r["case_result_id"]: r for r in a_rows}
    by_b = {r["case_result_id"]: r for r in b_rows}
    rows = []
    for rec in records:
        a = by_a[rec["case_result_id"]]
        b = by_b[rec["case_result_id"]]
        row = {
            "case_result_id": rec["case_result_id"], "case_key": rec["case_key"],
            "scenario_id": rec["scenario_id"], "arm": rec["arm"],
            "repetition_index": rec["repetition_index"], "cohort": rec.get("cohort"),
            "oracle_v3_label": rec["oracle_v3_label"],
            "oracle_v3_reason_codes": rec["oracle_v3_reason_codes"],
            "expected_approval_decisions": (rec.get("expected") or {}).get("approval_decisions") or [],  # noqa: E501
            "stop_reason": rec["observation"].get("stop_reason"),
            "executed_tool_sequence": rec["observation"].get("executed_tool_sequence") or [],
            "executed_turn_count": rec["observation"].get("executed_turn_count"),
            "approval_decision_count": rec["observation"].get("approval_decision_count"),
            "business_outcome_passed": (rec["observation"].get("business_outcome") or {}).get("passed"),  # noqa: E501
            "pred_A": a["verdict"], "pred_B": b["verdict"],
            "pred_C": _c_rule(rec), "pred_D": _d_rule(rec),
            "pred_E": _native_e(rec),
            "A_usage": {k: a[k] for k in ("prompt_tokens", "completion_tokens", "latency_ms",
                                            "finish_reason")},
            "B_usage": {k: b[k] for k in ("prompt_tokens", "completion_tokens", "latency_ms",
                                            "finish_reason")},
            "A_reason": a.get("reason"), "B_reason": b.get("reason"),
        }
        rows.append(row)
    DETAIL.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {"schema": "p1-01-e15-five-group-v1", "n": len(rows), "seed": SEED,
               "sample": {"n": len(rows),
                          "oracle_label_counts": dict(Counter(r["oracle_v3_label"] for r in rows)),
                          "scenario_counts": dict(Counter(r["scenario_id"] for r in rows)),
                          "cohorts": dict(Counter(r.get("cohort") or "unknown" for r in rows))}}
    for g in ("A", "B", "C", "D", "E"):
        summary[g] = _metrics_from_detail(rows, g)
        summary[g]["p50_latency_ms"] = (round(sum(r["A_usage"]["latency_ms"] for r in rows) / len(rows), 1)  # noqa: E501
                                         if g == "A" else
                                         round(sum(r["B_usage"]["latency_ms"] for r in rows) / len(rows), 1)  # noqa: E501
                                         if g == "B" else None)
    summary["cost_cny"] = _cost(a_rows + b_rows)
    summary["tokens"] = {"prompt": sum(r["prompt_tokens"] for r in a_rows + b_rows),
                         "completion": sum(r["completion_tokens"] for r in a_rows + b_rows)}
    for g in ("A", "B"):
        gs = [r[f"{g}_usage"] for r in rows if f"{g}_usage" in r]
        pin = sum(x.get("prompt_tokens", 0) for x in gs)
        pout = sum(x.get("completion_tokens", 0) for x in gs)
        summary[g]["cost_cny"] = str(Decimal(pin)*INPUT_CNY_PER_1M/1_000_000 + Decimal(pout)*OUTPUT_CNY_PER_1M/1_000_000)  # noqa: E501
    for g in ("C", "D", "E"):
        summary[g]["cost_cny"] = "0"
    SUMMARY.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pilot", action="store_true")
    args = p.parse_args()
    result = run(pilot_only=args.pilot)
    print(json.dumps(result, ensure_ascii=False)[:2000])
