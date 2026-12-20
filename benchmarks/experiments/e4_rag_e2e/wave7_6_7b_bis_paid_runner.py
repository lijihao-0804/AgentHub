"""Wave 7.6 7B-bis: three paid answer arms on one frozen R6b context.

``preflight`` is offline.  Provider traffic is possible only with
``run --dispatch-live``.  The runner uses the existing highhop capture and
P1Meter implementation; the corrected CoT parser is applied to R6b-cot.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.e4_rag_e2e import p1_05_run as prior
from benchmarks.experiments.e4_rag_e2e import wave7_scope
from benchmarks.experiments.e4_rag_e2e.highhop import paid_runner as highhop
from benchmarks.experiments.e4_rag_e2e.highhop.frozen_context import sha256
from benchmarks.experiments.e4_rag_e2e.highhop.wave7b_cot import (
    apply_cot_prompt_to_messages,
    parse_cot_response,
)
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

ROOT = Path(__file__).resolve().parents[3]
MODEL = "deepseek-v4.1-flash-1214"
CAP_CNY = Decimal("3")
PILOT_SIZE = 10
DEFAULT_SCOPE = ROOT / "docs/reviews/evidence/exp-e48/cot_fix_3hop_scope.json"
DEFAULT_TRAIN = ROOT / ".scratch/musique-official-20261218/musique_ans_v1.0_train.jsonl"
DEFAULT_WORK = ROOT / ".scratch/wave7.6-20261220/7b-bis-paid"
ARMS = ("R6b_base", "R6b_cot", "R6b_think")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _scope_from_manifest(
    path: Path, train_path: Path
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    cases = raw.get("selected_cases")
    if not isinstance(cases, list):
        cases = [{"id": q, "hops": 3, "group_id": q} for q in raw.get("query_ids", [])]
    if len(cases) != 52 or len({c.get("id") for c in cases}) != 52:
        raise ValueError("7B-bis scope must contain exactly 52 unique strict IDs")
    if any(c.get("hops") != 3 for c in cases):
        raise ValueError("7B-bis scope must contain only 3-hop cases")
    source_sha = hashlib.sha256(train_path.read_bytes()).hexdigest()
    expected_sha = raw.get("source", {}).get("train_sha256") or raw.get("train_sha256")
    if expected_sha and expected_sha != source_sha:
        raise ValueError("official train SHA-256 does not match frozen scope")
    wanted = {
        str(c["id"]): {
            "query_id": str(c["id"]),
            "hop": 3,
            "group_id": str(c.get("group_id") or c["id"]),
        }
        for c in cases
    }
    records = {str(r["id"]): r for r in _read_jsonl(train_path) if str(r.get("id")) in wanted}
    if set(records) != set(wanted):
        raise ValueError("frozen 7B-bis scope/source mismatch")
    ordered = list(wanted.values())
    return {
        "scope_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "train_sha256": source_sha,
        "cases": ordered,
        "pilot_query_ids": [c["query_id"] for c in ordered[:PILOT_SIZE]],
        "source_protocol": raw.get("protocol", "cot-fix-3hop-scope"),
    }, records


def load_scope(
    scope_path: Path, train_path: Path
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if scope_path.exists():
        return _scope_from_manifest(scope_path, train_path)
    # The current strict graph has 52 usable 3-hop IDs. Build that content-free
    # scope offline when the optional cot-fix manifest has not been materialized.
    built = wave7_scope.build_7b_bis_scope(train_path=train_path, allow_shortfall=True)
    if len(built["selected_cases"]) < PILOT_SIZE:
        raise ValueError("current strict 7B-bis pool is smaller than the 10-case pilot")
    tmp = ROOT / ".scratch" / "wave7.6-20261220" / "generated-7b-bis-scope.json"
    _atomic(tmp, built)
    return _scope_from_manifest(tmp, train_path)


def output_schema() -> dict[str, Any]:
    return {
        "schema": "wave7.6-7b-bis-three-arm-v1",
        "arms": list(ARMS),
        "files": [
            "manifest.json",
            "e47-contexts.jsonl",
            "attempts.jsonl",
            "raw_outputs.jsonl",
            "scores.jsonl",
            "pilot_gate.json",
            "summary.json",
        ],
        "billing": "P1Meter reserve before every physical attempt; settle or locked_no_retry",
    }


def _answer(receipt: dict[str, Any], arm: str) -> tuple[str, dict[str, Any]]:
    if arm == "R6b_cot":
        parsed = parse_cot_response(
            receipt.get("content"), finish_reason=receipt.get("finish_reason")
        )
        return parsed["answer"], {
            "valid_output_schema": parsed["valid"],
            "truncated": parsed["truncated"],
            "finish_reason": parsed["finish_reason"],
            "failure_reason": parsed.get("failure_reason"),
            "stripped_fence": parsed.get("stripped_fence", False),
        }
    return highhop._strict_answer(receipt)[0:2]


async def run(
    scope: dict[str, Any],
    records: dict[str, dict[str, Any]],
    work_dir: Path,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=False)
    ledger_path = work_dir / "attempts.jsonl"
    meter = prior.P1Meter(
        highhop._FlushOnWrite(ledger_path.open("a", encoding="utf-8", newline="\n")),
        [],
        ceiling=CAP_CNY,
    )
    pilot = list(scope["pilot_query_ids"])
    full = dict(
        scope, pilot_query_ids=pilot, frozen_case_ids=[c["query_id"] for c in scope["cases"]]
    )
    await highhop.capture_e47(
        scope=full,
        records=records,
        work_dir=work_dir,
        client=client,
        engine=None,
        dispatch_live=True,
        meter=meter,
        query_ids=pilot,
    )
    contexts = highhop.validate_capture(
        dict(full, cases=[c for c in scope["cases"] if c["query_id"] in pilot]),
        work_dir / "e47-contexts.jsonl",
    )
    scores: list[dict[str, Any]] = []
    for qid in pilot:
        for arm in ARMS:
            context = contexts[f"{qid}/R6b"]
            messages = json.loads(json.dumps(context["messages"], ensure_ascii=False))
            cfg = {
                "model": MODEL,
                "temperature": 0,
                "max_tokens": 1536 if arm == "R6b_think" else 1024,
                "enable_thinking": arm == "R6b_think",
            }
            if arm == "R6b_cot":
                messages = apply_cot_prompt_to_messages(messages)
            receipt = await meter.call(client, f"wave7.6/7b-bis/{qid}/{arm}", messages, cfg)
            answer, flags = _answer(receipt, arm)
            gold = [
                str(records[qid].get("answer", "")),
                *[str(x) for x in records[qid].get("answer_aliases", [])],
            ]
            metrics = highhop.prior.answer_metrics(answer, gold)
            scores.append(
                {
                    "query_id": qid,
                    "arm": arm,
                    "context_sha256": sha256(context["messages"]),
                    "prompt_sha256": sha256(messages),
                    "answer_em": metrics["exact_match"],
                    "answer_f1": metrics["token_f1"],
                    **flags,
                    "cost_cny": receipt.get("total_charge_cny", receipt.get("cost_cny")),
                    "logical_key": receipt.get("logical_key"),
                }
            )
    _atomic(
        work_dir / "pilot_gate.json",
        {
            "schema": "wave7.6-7b-bis-pilot-gate-v1",
            "pilot_cases": len(pilot),
            "pilot_spend_cny": str(meter.spent),
            "cap_cny": str(CAP_CNY),
            "status": "PASS" if meter.spent <= CAP_CNY else "BLOCKED_PILOT_COST_GATE",
        },
    )
    (work_dir / "scores.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in scores), encoding="utf-8"
    )
    status = "PILOT_PASSED_READY_FOR_REST" if meter.spent <= CAP_CNY else "BLOCKED_PILOT_COST_GATE"
    result = {
        "schema": "wave7.6-7b-bis-summary-v1",
        "status": status,
        "cases": len(scope["cases"]),
        "arms": list(ARMS),
        "pilot_cases": len(pilot),
        "spend_cny": str(meter.spent),
        "scope_sha256": scope["scope_sha256"],
    }
    _atomic(work_dir / "summary.json", result)
    return result


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("preflight", "run"))
    p.add_argument("--scope", type=Path, default=DEFAULT_SCOPE)
    p.add_argument("--train", type=Path, default=DEFAULT_TRAIN)
    p.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    p.add_argument("--dispatch-live", action="store_true")
    args = p.parse_args()
    scope, records = load_scope(args.scope, args.train)
    result = {
        "status": "READY_FOR_COST_PILOT",
        "schema": output_schema(),
        "cases": len(scope["cases"]),
        "arms": list(ARMS),
        "pilot_query_ids": scope["pilot_query_ids"],
        "cap_cny": str(CAP_CNY),
        "paid_api_calls": 0,
    }
    if args.command == "preflight":
        print(json.dumps(result, ensure_ascii=False))
        return
    if not args.dispatch_live:
        p.error("run requires --dispatch-live; preflight never dispatches")
    base, key = (
        os.environ.get("AGENTHUB_RAG_BASE_URL", ""),
        os.environ.get("AGENTHUB_RAG_API_KEY", ""),
    )
    if not key or not _is_verified_aliyun_beijing_openai_endpoint(base):
        raise ValueError("run requires verified Bailian Beijing endpoint and API key")

    async def execute() -> dict[str, Any]:
        async with httpx.AsyncClient(
            base_url=base.rstrip("/") + "/",
            trust_env=False,
            timeout=120,
            transport=httpx.AsyncHTTPTransport(retries=0),
            headers={"Authorization": "Bearer " + key},
        ) as client:
            return await run(scope, records, args.work_dir, client)

    print(json.dumps(asyncio.run(execute()), ensure_ascii=False))


if __name__ == "__main__":
    main()
