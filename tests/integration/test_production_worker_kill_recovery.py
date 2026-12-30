"""Problem 3 Acceptance Test: REAL Celery Worker OS Kill (`proc.kill()`) & Autonomous Recovery.

Zero paid API calls (¥0). Zero test SQL `UPDATE` hacks. Zero manual recovery calls.
Uses:
- Real isolated PostgreSQL 16 database (113 Alembic migrations + LangGraph PG checkpoint)
- Real Redis 7 broker (isolated DB 14 + unique queue)
- Real Celery Worker OS subprocesses (`celery_app.worker_main(["worker", "--pool=solo", ...])`)
- Real `agenthub.resume_agent_run` and `agenthub.reconcile_approval_runs` Celery tasks
- Real `AgentRunService`, `ApprovalService`, `ActionRuntime`, `RefundOrderService`, `orders` DB
- Real OS process kill (`worker1_proc.kill()`) at 3 crash windows x 2 rounds = 6 rounds:
  1. `after_approval_before_exec` (2 rounds) -> lease expires -> `reconcile_approval_runs` ->
     autonomously dispatches `resume_agent_run` -> Worker 2 executes ONCE -> `SUCCEEDED` (0 dup)
  2. `after_write_before_receipt` (2 rounds) -> lease expires -> `reconcile_approval_runs` ->
     sees `CLAIMED` -> autonomously escalates `UNKNOWN_OUTCOME` + `NEEDS_ATTENTION` (0 dup)
  3. `after_receipt_before_checkpoint` (2 rounds) -> lease expires -> `reconcile_approval_runs` ->
     probes PG checkpoint (`completed_anchor`) -> autonomously dispatches `resume_agent_run` ->
     Worker 2 replays from committed receipt WITHOUT re-executing -> `SUCCEEDED` (0 dup)

The pause hook in Worker 1 ONLY writes a marker file (`READY:<pid>`) and sleeps until
`worker1_proc.kill()` terminates the OS process; it NEVER mutates any DB status or decision.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.approvals.models import Approval
from packages.control_plane.product_control_plane import BuiltinToolCatalog
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.actions import ActionRuntime
from packages.tools.models import Order, Refund
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    ApprovalEvidence,
    ScriptedApprovalGateway,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
TEST_REDIS_URL = os.environ.get("AGENTHUB_TEST_REDIS_URL", "redis://127.0.0.1:6379/14").strip()
ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


def _refund_tool_spec() -> dict[str, object]:
    entry = BuiltinToolCatalog.get("refund_order")
    assert entry is not None
    return {
        "kind": "builtin",
        "identity": "refund_order",
        "description": entry["description"],
        "input_schema": entry["input_schema"],
        "effect": entry["effect"],
        "risk_level": entry["risk_level"],
        "approval_policy": entry["approval_policy"],
        "timeout_seconds": entry["timeout_seconds"],
    }


def _start_celery_worker_subprocess(
    *,
    queue: str,
    db_url: str,
    redis_url: str,
    crash_window: str = "",
    marker_file: str = "",
    pid_file: str = "",
) -> subprocess.Popen[str]:
    """Spawn a REAL separate OS Celery worker subprocess on the isolated queue."""
    env = os.environ.copy()
    env.update(
        {
            "AGENTHUB_TESTING": "true",
            "AGENTHUB_TEST_QUEUE": queue,
            "AGENTHUB_DATABASE_URL": db_url,
            "AGENTHUB_REDIS_URL": redis_url,
            "AGENTHUB_RUN_EXECUTION_IN_WORKER": "true",
            "AGENTHUB_RUN_EXECUTION_LEASE_SECONDS": "3",
            "AGENTHUB_RUN_EXECUTION_LEASE_RENEW_SECONDS": "1.0",
            "AGENTHUB_APPROVAL_RECONCILIATION_INTERVAL_SECONDS": "2.0",
            "AGENTHUB_CELERY_VISIBILITY_TIMEOUT_SECONDS": "15",
            "WORKER_CRASH_WINDOW": crash_window,
            "WORKER_MARKER_FILE": marker_file,
            "WORKER_PID_FILE": pid_file,
            "PYTHONPATH": str(ROOT),
        }
    )
    return subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", __file__, "--worker-queue", queue],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_for_file(path: Path, timeout: float = 25.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            txt = path.read_text(encoding="utf-8").strip()
            if txt:
                return txt
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for marker file {path}")


@pytest.mark.asyncio
async def test_problem3_real_celery_worker_kill_and_autonomous_recovery_6_rounds(
    db_factory,
) -> None:
    """Verify 3 crash windows x 2 rounds = 6 real OS worker kills + autonomous recovery."""
    import redis

    # Flush ONLY isolated test Redis DB 14 before starting
    rconn = redis.Redis.from_url(TEST_REDIS_URL)
    rconn.flushdb()

    queue = f"prod_wk_{uuid4().hex[:8]}"
    os.environ["AGENTHUB_TESTING"] = "true"
    os.environ["AGENTHUB_TEST_QUEUE"] = queue
    os.environ["AGENTHUB_DATABASE_URL"] = TEST_DATABASE_URL
    os.environ["AGENTHUB_REDIS_URL"] = TEST_REDIS_URL
    os.environ["AGENTHUB_RUN_EXECUTION_LEASE_SECONDS"] = "3"
    os.environ["AGENTHUB_RUN_EXECUTION_LEASE_RENEW_SECONDS"] = "1.0"
    from packages.core.config.settings import get_settings

    get_settings.cache_clear()

    from apps.worker.celery_app import create_celery_app

    celery_client = create_celery_app(get_settings())

    async with db_factory() as session:
        base = await _seed(
            session,
            label=f"p3-wk-{uuid4().hex[:8]}",
            tool_spec=_refund_tool_spec(),
        )
        ws_id = base["workspace_id"]
        owner_id = base["user"].id
        await session.commit()

    owner_ctx = base["context"].model_copy(
        update={
            "permissions": frozenset(
                set(base["context"].permissions)
                | {"agent_run", "tool_run", "workspace_read", "approve_action"}
            )
        }
    )
    checkpoint = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())

    windows = [
        ("after_approval_before_exec", "SUCCEEDED", "SUCCEEDED"),
        ("after_write_before_receipt", "NEEDS_ATTENTION", "UNKNOWN_OUTCOME"),
        ("after_receipt_before_checkpoint", "SUCCEEDED", "SUCCEEDED"),
    ]
    records: list[dict[str, object]] = []

    with tempfile.TemporaryDirectory(prefix="agenthub_p3_wk_") as tmp:
        tmp_path = Path(tmp)

        for window, want_run_status, want_exec_status in windows:
            for rnd in range(1, 3):
                order_ref = f"ORD-WK-{window[:5].upper()}-{rnd}-{uuid4().hex[:4]}"
                async with db_factory() as s_ord:
                    s_ord.add(
                        Order(
                            workspace_id=ws_id,
                            owner_user_id=owner_id,
                            order_ref=order_ref,
                            amount_fen=19900,
                            currency="CNY",
                            state="OPEN",
                        )
                    )
                    await s_ord.commit()

                # 1. Start formal AgentRun -> pauses at WAITING_APPROVAL -> formal Approval APPROVED
                gw = ScriptedApprovalGateway()
                gw.responses[0] = ModelResponse(
                    content="",
                    provider="fake",
                    model="frozen-model-a",
                    tool_calls=(
                        ModelToolCall(
                            provider_tool_call_id=f"tc-{order_ref}",
                            name="refund_order",
                            arguments={
                                "order_ref": order_ref,
                                "amount_fen": 19900,
                                "currency": "CNY",
                                "scope_mode": "FULL_ORDER",
                                "refund_channel": "ORIGINAL",
                                "beneficiary": "SELF",
                                "timing": "IMMEDIATE",
                            },
                        ),
                    ),
                )
                gw.responses[1] = ModelResponse(
                    content=f"订单 {order_ref} 退款已完成。",
                    provider="fake",
                    model="frozen-model-a",
                )
                rt_init = AgentRunService(
                    db_factory,
                    model_gateway_factory=lambda _s, _gw=gw: _gw,
                    approval_service=approvals,
                    action_runtime=ActionRuntime(session_factory=db_factory),
                    checkpoint_adapter=checkpoint,
                    **run_policies(),
                )
                wait_res = await rt_init.run(
                    owner_ctx,
                    agent_version_id=base["version"].id,
                    input_text=f"请帮我把订单{order_ref}全额原路退给我。",
                )
                assert wait_res.status == "WAITING_APPROVAL"
                async with db_factory() as s_a:
                    appr = await s_a.scalar(
                        select(Approval).where(Approval.run_id == wait_res.run_id)
                    )
                    assert appr is not None
                    appr_id = appr.id
                    logical_action_id = appr.logical_action_id

                # Approve via formal ApprovalService (sets resume_pending=True in PG)
                await approvals.decide(
                    owner_ctx, appr_id, decision=ApprovalDecisionStatus.APPROVED, reason="ok"
                )

                # 2. Launch REAL Celery Worker 1 with pause-only hook at `window`
                w1_pid_file = tmp_path / f"w1_{window}_{rnd}.pid"
                w1_marker = tmp_path / f"w1_{window}_{rnd}.ready"
                w1_proc = _start_celery_worker_subprocess(
                    queue=queue,
                    db_url=TEST_DATABASE_URL,
                    redis_url=TEST_REDIS_URL,
                    crash_window=window,
                    marker_file=str(w1_marker),
                    pid_file=str(w1_pid_file),
                )
                w2_proc: subprocess.Popen[str] | None = None
                try:
                    w1_pid = int(_wait_for_file(w1_pid_file, timeout=25.0))
                    # 3. Enqueue REAL formal `agenthub.resume_agent_run` task to Redis broker
                    resume_async = celery_client.send_task(
                        "agenthub.resume_agent_run",
                        args=[str(wait_res.run_id), str(appr_id)],
                        queue=queue,
                    )
                    # Wait until Worker 1 reaches the exact crash window inside formal execution
                    marker_val = _wait_for_file(w1_marker, timeout=25.0)
                    assert marker_val == f"READY:{w1_pid}"

                    # 4. REAL OS PROCESS KILL of Worker 1 (TerminateProcess / SIGKILL)
                    w1_proc.kill()
                    w1_exit = w1_proc.wait(timeout=10.0)
                    assert w1_exit != 0

                    # 5. Wait naturally for the 3s DB execution lease to expire (NO SQL hacks!)
                    await asyncio.sleep(3.8)

                    # 6. Launch CLEAN REAL Celery Worker 2 (distinct OS PID, ZERO crash hooks)
                    w2_pid_file = tmp_path / f"w2_{window}_{rnd}.pid"
                    w2_proc = _start_celery_worker_subprocess(
                        queue=queue,
                        db_url=TEST_DATABASE_URL,
                        redis_url=TEST_REDIS_URL,
                        pid_file=str(w2_pid_file),
                    )
                    w2_pid = int(_wait_for_file(w2_pid_file, timeout=25.0))
                    assert w2_pid != w1_pid

                    # 7. Enqueue formal `agenthub.reconcile_approval_runs` (Beat periodic task)
                    # Worker 2 runs ApprovalReconciliationService autonomously, fences expired
                    # lease, probes PG checkpoint, and either escalates to NEEDS_ATTENTION or
                    # autonomously enqueues `agenthub.resume_agent_run` to complete the run!
                    reconcile_async = celery_client.send_task(
                        "agenthub.reconcile_approval_runs",
                        queue=queue,
                    )

                    # Poll PG until formal autonomous recovery reaches expected terminal state
                    deadline = time.monotonic() + 25.0
                    final_run = None
                    final_appr = None
                    while time.monotonic() < deadline:
                        async with db_factory() as s_chk:
                            final_run = await s_chk.scalar(
                                select(AgentRun).where(AgentRun.id == wait_res.run_id)
                            )
                            final_appr = await s_chk.scalar(
                                select(Approval).where(Approval.id == appr_id)
                            )
                        if (
                            final_run is not None
                            and final_run.status == want_run_status
                            and final_appr is not None
                            and final_appr.execution_status == want_exec_status
                        ):
                            break
                        await asyncio.sleep(0.3)

                    assert final_run is not None and final_run.status == want_run_status, (
                        f"{window} r{rnd}: run={getattr(final_run, 'status', None)}, "
                        f"fail={getattr(final_run, 'failure_code', None)}, "
                        f"appr={getattr(final_appr, 'execution_status', None)}"
                    )
                    assert (
                        final_appr is not None and final_appr.execution_status == want_exec_status
                    )

                    async with db_factory() as s_fin:
                        ord_row = await s_fin.scalar(
                            select(Order).where(
                                Order.workspace_id == ws_id, Order.order_ref == order_ref
                            )
                        )
                        rfnds = list(
                            await s_fin.scalars(
                                select(Refund).where(
                                    Refund.workspace_id == ws_id, Refund.order_id == ord_row.id
                                )
                            )
                        )
                    assert len(rfnds) == 1
                    assert ord_row.state == "REFUNDED"
                    records.append(
                        {
                            "window": window,
                            "round": rnd,
                            "order_ref": order_ref,
                            "run_id": str(wait_res.run_id),
                            "approval_id": str(appr_id),
                            "logical_action_id": logical_action_id,
                            "resume_task_id": str(resume_async.id),
                            "reconcile_task_id": str(reconcile_async.id),
                            "worker1_pid": w1_pid,
                            "worker1_exit_code": w1_exit,
                            "worker2_pid": w2_pid,
                            "distinct_pids": w1_pid != w2_pid,
                            "final_run_status": final_run.status,
                            "final_execution_status": final_appr.execution_status,
                            "refund_rows": len(rfnds),
                            "duplicate_writes": max(0, len(rfnds) - 1),
                            "order_state": ord_row.state,
                        }
                    )
                finally:
                    for proc in (w1_proc, w2_proc):
                        if proc is not None and proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=5.0)
                            except subprocess.TimeoutExpired:
                                proc.kill()

    rconn.flushdb()
    auto_recovered = sum(1 for r in records if r["final_run_status"] == "SUCCEEDED")
    safe_escalated = sum(1 for r in records if r["final_run_status"] == "NEEDS_ATTENTION")
    dup_writes = sum(int(r["duplicate_writes"]) for r in records)
    assert len(records) == 6
    assert auto_recovered == 4
    assert safe_escalated == 2
    assert dup_writes == 0

    out_path = ROOT / "docs/reviews/final-benchmark/observations/prod_worker_kill_recovery_6.json"
    out_path.write_text(
        json.dumps(
            {
                "experiment": "PROBLEM_3_real_celery_worker_kill_autonomous_recovery_6",
                "total_rounds": len(records),
                "distinct_worker_pids_verified": sum(1 for r in records if r["distinct_pids"]),
                "auto_recovered_succeeded": auto_recovered,
                "safe_escalated_needs_attention": safe_escalated,
                "duplicate_writes": dup_writes,
                "rounds": records,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _run_celery_worker_child(queue: str) -> None:
    """Child OS process entrypoint launching the REAL AgentHub Celery worker."""
    from celery.signals import worker_ready

    import apps.worker.tasks.agent_runs as ar_tasks
    from apps.worker.celery_app import create_celery_app
    from packages.approvals import ApprovalService as _ApprovalService
    from packages.core.config.settings import get_settings
    from packages.support.refund_service import RefundOrderService

    get_settings.cache_clear()
    settings = get_settings()
    app = create_celery_app(settings)

    crash_window = os.environ.get("WORKER_CRASH_WINDOW", "").strip()
    marker_file = os.environ.get("WORKER_MARKER_FILE", "").strip()
    pid_file = os.environ.get("WORKER_PID_FILE", "").strip()

    @worker_ready.connect
    def _on_ready(**_kwargs):
        if pid_file:
            Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")

    # Provider-boundary zero-cost fake model gateway for post-tool final response
    class _ZeroCostGateway:
        async def generate_resolved(self, context, plan, request):
            del context, plan, request
            return ModelResponse(
                content="退款已完成并已核对回执。", provider="fake", model="frozen-model-a"
            )

    orig_build = ar_tasks._build_service

    def _wrapped_build(cfg, factory):
        svc = orig_build(cfg, factory)
        svc.model_gateway_factory = lambda _s: _ZeroCostGateway()
        return svc

    ar_tasks._build_service = _wrapped_build

    def _pause_for_kill() -> None:
        if marker_file:
            Path(marker_file).write_text(f"READY:{os.getpid()}", encoding="utf-8")
        time.sleep(120)

    # Pure pause-only hooks (ONLY signal READY and sleep until OS proc.kill(); NEVER mutate state!)
    if crash_window == "after_approval_before_exec":
        orig_trans = AgentRunService._transition_resume_to_running

        async def _pause_before_exec(self, *args, **kwargs):
            res = await orig_trans(self, *args, **kwargs)
            _pause_for_kill()
            return res

        AgentRunService._transition_resume_to_running = _pause_before_exec

    elif crash_window == "after_write_before_receipt":
        orig_exec = RefundOrderService.execute_refund

        async def _pause_after_write(self, *args, **kwargs):
            result = await orig_exec(self, *args, **kwargs)
            _pause_for_kill()
            return result

        RefundOrderService.execute_refund = _pause_after_write

    elif crash_window == "after_receipt_before_checkpoint":
        orig_complete = _ApprovalService.complete_execution

        async def _pause_after_receipt(self, *args, **kwargs):
            result = await orig_complete(self, *args, **kwargs)
            _pause_for_kill()
            return result

        _ApprovalService.complete_execution = _pause_after_receipt

    app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--concurrency=1",
            "--loglevel=WARNING",
            "-Q",
            queue,
        ]
    )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker-queue":
        _run_celery_worker_child(sys.argv[2])
