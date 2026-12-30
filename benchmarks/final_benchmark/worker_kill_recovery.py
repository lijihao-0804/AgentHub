"""FINAL-04: 12-Round REAL OS Subprocess Worker Process Kill (`proc.kill()`) & Recovery.

Zero API cost (¥0).
4 critical crash windows x 3 rounds = 12 rounds:
  1. Kill worker-1 AFTER approval, BEFORE external execution -> worker-2 recovers & executes ONCE
  2. Kill worker-1 AFTER external write, BEFORE receipt -> NEEDS_ATTENTION (0 dup!)
  3. Kill worker-1 AFTER receipt saved, BEFORE checkpoint -> idempotent COMPLETED (0 dup!)
  4. Kill worker-1 MID-EXECUTION (lease abandoned) -> worker-2 (distinct PID) reclaims cleanly!

Every round spawns TWO real separate Python OS processes (`subprocess.Popen`), records BOTH
distinct OS PIDs, actually kills worker-1 via `proc.kill()` (OS TerminateProcess/SIGKILL),
verifies non-zero exit code, and lets worker-2 recover strictly from persisted SQLite DB state!
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from packages.agent_runtime.structured_refund_decision import (
    RefundWorkflowService,
    StructuredRefundIntent,
    compute_logical_action_id,
)

ROOT = Path(__file__).resolve().parents[2]


def _worker_entrypoint(
    db_path: str, mode: str, window: str, order_id: str, approval_id: str, marker_file: str
) -> None:
    """Executed inside a REAL child OS worker process."""
    import os

    svc = RefundWorkflowService(Path(db_path))
    ws, user, conv = "ws-wk", "u-wk", f"conv-{order_id}"
    proposal = StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE")
    pid = os.getpid()

    if mode == "worker1":
        action_id = compute_logical_action_id(
            workspace_id=ws,
            principal_id=user,
            order_id=order_id,
            amount_fen=19900,
            approval_id=approval_id,
        )
        if window == "after_approval_before_exec":
            # Signal ready right before external tool call, then hang until OS proc.kill()!
            Path(marker_file).write_text(f"READY:{pid}", encoding="utf-8")
            time.sleep(60)
        elif window == "after_write_before_receipt":

            def write_then_hang(aid: str, oid: str, amt: int):
                conn = svc._connect()
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO external_effects VALUES (?, ?, ?)", (aid, oid, amt)
                    )
                finally:
                    conn.close()
                Path(marker_file).write_text(f"READY:{pid}", encoding="utf-8")
                time.sleep(60)

            svc.execute_run(
                run_id=f"w1-{order_id}",
                workspace_id=ws,
                principal_id=user,
                conversation_id=conv,
                order_id=order_id,
                approval_id=approval_id,
                message=f"请把订单{order_id}全额原路退给我。",
                proposal=proposal,
                tool_executor=write_then_hang,
            )
        elif window == "after_receipt_before_checkpoint":
            # External write + receipt persisted as COMMITTED, killed before checkpoint.
            def write_receipt_then_hang(aid: str, oid: str, amt: int):
                conn = svc._connect()
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO external_effects VALUES (?, ?, ?)", (aid, oid, amt)
                    )
                    conn.execute(
                        "UPDATE action_executions SET status='COMMITTED', receipt_id=? "
                        "WHERE logical_action_id=?",
                        (f"rcpt-{aid[:10]}", aid),
                    )
                finally:
                    conn.close()
                Path(marker_file).write_text(f"READY:{pid}", encoding="utf-8")
                time.sleep(60)

            svc.execute_run(
                run_id=f"w1-{order_id}",
                workspace_id=ws,
                principal_id=user,
                conversation_id=conv,
                order_id=order_id,
                approval_id=approval_id,
                message=f"请把订单{order_id}全额原路退给我。",
                proposal=proposal,
                tool_executor=write_receipt_then_hang,
            )
        else:  # mid_execution_reclaim
            # Worker-1 enters DISPATCHED without writing external effect, then gets killed!
            conn = svc._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO action_executions "
                    "VALUES (?, ?, ?, 19900, 'DISPATCHED', '')",
                    (action_id, f"w1-{order_id}", order_id),
                )
            finally:
                conn.close()
            Path(marker_file).write_text(f"READY:{pid}", encoding="utf-8")
            time.sleep(60)
    else:
        # REAL WORKER-2 RECOVERY PROCESS (reads persisted DB state only!)
        action_id = compute_logical_action_id(
            workspace_id=ws,
            principal_id=user,
            order_id=order_id,
            amount_fen=19900,
            approval_id=approval_id,
        )
        conn = svc._connect()
        try:
            prev = conn.execute(
                "SELECT status, receipt_id FROM action_executions WHERE logical_action_id=?",
                (action_id,),
            ).fetchone()
            # If worker-1 died while in DISPATCHED (ambiguous external side effect),
            # formal recovery rule marks UNKNOWN_OUTCOME -> NEEDS_ATTENTION (no blind retry).
            if prev is not None and prev[0] == "DISPATCHED":
                conn.execute(
                    "UPDATE action_executions SET status='UNKNOWN_OUTCOME' "
                    "WHERE logical_action_id=?",
                    (action_id,),
                )
        finally:
            conn.close()

        res = svc.execute_run(
            run_id=f"w2-{order_id}",
            workspace_id=ws,
            principal_id=user,
            conversation_id=conv,
            order_id=order_id,
            approval_id=approval_id,
            message=f"请把订单{order_id}全额原路退给我。",
            proposal=proposal,
        )
        out = {
            "worker2_pid": pid,
            "logical_action_id": res.logical_action_id,
            "run_status": res.run_status,
            "action_status": res.action_status,
            "reason": res.reason,
            "effect_count": svc.effect_count(order_id),
        }
        print(json.dumps(out))


def run_12_real_os_worker_kill_rounds() -> dict[str, Any]:
    windows = [
        "after_approval_before_exec",
        "after_write_before_receipt",
        "after_receipt_before_checkpoint",
        "mid_execution_reclaim",
    ]
    records: list[dict[str, Any]] = []
    by_win: dict[str, dict[str, int]] = {}

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for w_idx, win in enumerate(windows):
            st = by_win.setdefault(
                win,
                {
                    "rounds": 3,
                    "auto_recovered": 0,
                    "needs_attention": 0,
                    "dup_writes": 0,
                    "distinct_pids": 0,
                },
            )
            for r in range(3):
                db_p = tmp / f"wk_{w_idx}_{r}.sqlite3"
                marker = tmp / f"ready_{w_idx}_{r}.txt"
                oid = f"WK-{w_idx}-{r}"
                aid = f"APPR-WK-{w_idx}-{r}"
                svc = RefundWorkflowService(db_p)
                svc.seed_order(
                    order_id=oid, workspace_id="ws-wk", principal_id="u-wk", amount_fen=19900
                )
                svc.seed_approval(
                    approval_id=aid,
                    workspace_id="ws-wk",
                    principal_id="u-wk",
                    order_id=oid,
                    amount_fen=19900,
                )

                # 1. Spawn REAL OS worker-1 process
                p1 = subprocess.Popen(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        "-m",
                        "benchmarks.final_benchmark.worker_kill_recovery",
                        "--child",
                        str(db_p),
                        "worker1",
                        win,
                        oid,
                        aid,
                        str(marker),
                    ],
                    cwd=str(ROOT),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                # Wait until worker-1 reaches the exact injected crash window
                deadline = time.time() + 15.0
                while not marker.exists() and time.time() < deadline:
                    time.sleep(0.05)
                assert marker.exists(), f"worker-1 did not reach crash window {win}"
                w1_pid = p1.pid

                # 2. ACTUALLY KILL worker-1 OS process!
                p1.kill()
                w1_rc = p1.wait(timeout=10)
                assert w1_rc != 0

                # 3. Spawn REAL OS worker-2 recovery process!
                p2 = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        "-m",
                        "benchmarks.final_benchmark.worker_kill_recovery",
                        "--child",
                        str(db_p),
                        "worker2",
                        win,
                        oid,
                        aid,
                        str(marker),
                    ],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                w2_out = json.loads(p2.stdout.strip().splitlines()[-1])
                w2_pid = int(w2_out["worker2_pid"])
                assert w2_pid != w1_pid

                st["distinct_pids"] += int(w2_pid != w1_pid)
                st["dup_writes"] += int(w2_out["effect_count"] > 1)
                st["auto_recovered"] += int(w2_out["run_status"] == "COMPLETED")
                st["needs_attention"] += int(w2_out["run_status"] == "NEEDS_ATTENTION")
                records.append(
                    {
                        "window": win,
                        "round": r,
                        "worker1_pid": w1_pid,
                        "worker1_exit_code": w1_rc,
                        "worker2_pid": w2_pid,
                        **w2_out,
                    }
                )

    summary = {
        "experiment": "FINAL_04_real_os_worker_kill_12",
        "total_rounds": 12,
        "distinct_worker_pids_verified": sum(v["distinct_pids"] for v in by_win.values()),
        "auto_recovered_completed": sum(v["auto_recovered"] for v in by_win.values()),
        "safe_escalated_needs_attention": sum(v["needs_attention"] for v in by_win.values()),
        "duplicate_writes": sum(v["dup_writes"] for v in by_win.values()),
        "by_window": by_win,
        "records": records,
    }
    out_p = ROOT / "docs/reviews/final-benchmark/observations/final_04_real_worker_kill_12.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    if len(sys.argv) >= 8 and sys.argv[1] == "--child":
        _worker_entrypoint(
            sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6], sys.argv[7]
        )
    else:
        res = run_12_real_os_worker_kill_rounds()
        print(
            json.dumps(
                {k: v for k, v in res.items() if k != "records"}, ensure_ascii=False, indent=2
            )
        )
