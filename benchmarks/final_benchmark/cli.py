"""Unified CLI entry point for offline recomputation and zero-cost runtime smoke tests."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from benchmarks.final_benchmark.common.budget import BenchmarkBudget
from benchmarks.final_benchmark.common.statistics import linear_percentile, zero_error_upper_bound
from packages.agent_runtime.structured_refund_decision import (
    StructuredRefundIntent,
    evaluate_structured_refund,
)
from packages.evaluation.scoring.hybrid_judge import hybrid_judge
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

    # 2. Production two-layer hybrid judge smoke check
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
    hj = hybrid_judge(row, llm_verdict="PASS")
    if hj.label != "FAIL" or hj.source != "structural_gate":
        raise RuntimeError("Hybrid judge structural gate smoke failed")

    # 3. Budget & statistics smoke check
    with tempfile.TemporaryDirectory() as td:
        b = BenchmarkBudget(Path(td) / "smoke.sqlite3", ceiling_cny=1.0)
        tok = b.reserve("smoke-1", "smoke", max_input_tokens=100, max_output_tokens=50)
        b.settle(tok, 100, 50)
        s = b.summary()
        if s["metered_count"] != 1:
            raise RuntimeError("Budget smoke failed")

    return {
        "status": "SMOKE_PASS",
        "refund_ok": ev_ok.action,
        "refund_deny": ev_deny.action,
        "hybrid_gate": f"{hj.label}:{hj.source}",
        "p50_check": linear_percentile([10.0, 20.0, 30.0, 40.0], 0.5),
        "ub600_check": zero_error_upper_bound(600),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentHub Final Benchmark CLI")
    parser.add_argument("command", choices=("recompute", "smoke"))
    args = parser.parse_args(argv)
    if args.command == "recompute":
        print(json.dumps(verify_all(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(run_smoke(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
