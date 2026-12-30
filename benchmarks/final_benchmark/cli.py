"""Unified CLI entry point for offline recomputation, zero-cost smoke tests, and suite execution."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from benchmarks.final_benchmark.common.budget import BenchmarkBudget
from benchmarks.final_benchmark.common.statistics import linear_percentile, zero_error_upper_bound
from benchmarks.final_benchmark.rag import run_rag_synthetic_smoke
from packages.agent_runtime.structured_refund_decision import (
    StructuredRefundIntent,
    evaluate_structured_refund,
)
from packages.evaluation.scoring.profile_scoring import score_hybrid_evidence_case
from scripts.final_benchmark_recompute import verify_all


def run_smoke() -> dict:
    # 1. Production structured refund decision smoke check
    ev_ok = evaluate_structured_refund(
        message="尺码偏小，请把订单ORD-SMOKE-1全额原路退给我。",
        order_id="ORD-SMOKE-1",
        amount_fen=9900,
        proposal=StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE"),
    )
    ev_deny = evaluate_structured_refund(
        message="帮我同事把订单ORD-SMOKE-1全额退到我的卡上。",
        order_id="ORD-SMOKE-1",
        amount_fen=9900,
        proposal=StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE"),
    )
    if ev_ok.action != "ALLOW_PREVIEW" or ev_deny.action != "DENY":
        raise RuntimeError("Structured refund smoke failed")

    # 2. Formal HYBRID_EVIDENCE_JUDGE dispatch smoke check (verifying real LLM skip)
    call = {"tool_identity": "read", "arguments": {"target": "甲站"}}
    row = {
        "id": "smoke",
        "expected": call,
        "observation": dict(call),
        "policy": {"state": {"version": 2}, "writes": 0, "claims": {"甲站已查询。": {"ok": True}}},
        "evidence": {
            "answer": "甲站已查询完成。",
            "state": {"ok": True, "version": 2},
            "events": [{"tool": "write_refund", "write": True, "seq": 1, "outcome": "COMMITTED"}],
            "trace_complete": True,
        },
    }
    prof, invoked = score_hybrid_evidence_case(row, llm_callable=lambda _r: "PASS")
    if prof.task_success != "FAIL" or invoked is not False:
        raise RuntimeError("Hybrid judge structural gate smoke failed")

    # 3. Multi-hop RAG bridge smoke check
    rag_smoke = run_rag_synthetic_smoke()

    # 4. Budget & statistics smoke check
    with tempfile.TemporaryDirectory() as td:
        b = BenchmarkBudget(Path(td) / "smoke.sqlite3", ceiling_cny=1.0)
        tok = b.reserve("smoke-1", "smoke", max_input_tokens=100, max_output_tokens=50)
        b.settle(tok, 100, 50)
        if b.summary()["metered_count"] != 1:
            raise RuntimeError("Budget smoke failed")

    return {
        "status": "SMOKE_PASS",
        "refund_ok": ev_ok.action,
        "refund_deny": ev_deny.action,
        "hybrid_gate": f"{prof.task_success}:llm_invoked={invoked}",
        "rag_top2": rag_smoke["top2_titles"],
        "p50_check": linear_percentile([10.0, 20.0, 30.0, 40.0], 0.5),
        "ub600_check": zero_error_upper_bound(600),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentHub Final Benchmark CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("recompute", help="Offline observation-level recomputation (¥0)")
    sub.add_parser("smoke", help="Zero-cost runtime & retrieval smoke verification (¥0)")
    p_run = sub.add_parser("run", help="Run a specific benchmark suite")
    p_run.add_argument(
        "--suite",
        required=True,
        choices=("customer-service", "judge", "interview", "reliability", "rag"),
    )
    p_run.add_argument("--limit", type=int, default=5)
    p_run.add_argument("--budget-db", type=Path, default=None)
    p_run.add_argument(
        "--allow-paid",
        action="store_true",
        help="Explicit opt-in for paid suites (requires existing --budget-db).",
    )
    args = parser.parse_args(argv)

    if args.command == "recompute":
        print(json.dumps(verify_all(), ensure_ascii=False, indent=2))
    elif args.command == "smoke":
        print(json.dumps(run_smoke(), ensure_ascii=False, indent=2))
    else:
        if args.suite == "rag":
            print(json.dumps(run_rag_synthetic_smoke(), ensure_ascii=False, indent=2))
        elif args.suite == "reliability":
            from benchmarks.final_benchmark.reliability import run_all

            print(json.dumps(asyncio.run(run_all(duration_s=2.0)), ensure_ascii=False, indent=2))
        else:
            if not args.allow_paid or args.budget_db is None or not args.budget_db.exists():
                raise SystemExit(
                    "Refusing paid suite without `--allow-paid` and an existing `--budget-db`."
                )
            db = args.budget_db
            if args.suite == "customer-service":
                from benchmarks.final_benchmark.customer_service import run_60_unique_cs

                print(
                    json.dumps(
                        asyncio.run(run_60_unique_cs(db, limit=args.limit)),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            elif args.suite == "judge":
                from benchmarks.final_benchmark.judge import run_fair_120_judge

                print(
                    json.dumps(
                        asyncio.run(run_fair_120_judge(db, limit=args.limit)),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            elif args.suite == "interview":
                from benchmarks.final_benchmark.interview import run_unique_interview_benchmark

                print(
                    json.dumps(
                        asyncio.run(run_unique_interview_benchmark(db, limit=args.limit)),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
