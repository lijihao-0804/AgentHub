"""State and ownership decision table for graph, worker and reconciliation callers."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.run_transitions import (
    apply_approval_state,
    has_unknown_delegation,
    mark_terminal,
    owns_execution,
    request_cancel,
    resume_wait,
)

NOW = datetime(2026, 12, 21, tzinfo=UTC)


def _run(status="WAITING_APPROVAL", *, unknown=False):
    return SimpleNamespace(
        status=status,
        execution_owner="owner",
        execution_lease_expires_at=NOW + timedelta(seconds=1),
        waiting_approval_id=uuid4(),
        resume_pending=True,
        completed_at=None,
        failure_code=None,
        event_log_complete=True,
        subtask_checkpoints={"results": {"child": {"trace": {"unknown": unknown}}}},
    )


@pytest.mark.parametrize(
    ("owner", "ttl", "match", "ok"),
    [
        ("owner", 1, True, True),
        ("owner", 0, True, False),
        ("owner", -1, True, False),
        ("other", 1, True, False),
        ("owner", 1, False, False),
        (None, 1, True, False),
    ],
)
def test_wait_consumption(owner, ttl, match, ok):
    run = _run()
    run.execution_lease_expires_at = NOW + timedelta(seconds=ttl)
    original = vars(run).copy()
    assert owns_execution(run, owner, NOW) is (owner == "owner" and ttl > 0)
    assert resume_wait(run, owner, run.waiting_approval_id if match else uuid4(), NOW) is ok
    if ok:
        assert run.status == "RUNNING" and not run.event_log_complete
    else:
        assert vars(run) == original


@pytest.mark.parametrize("target", ["FAILED", "CANCELLED", "SUCCEEDED"])
@pytest.mark.parametrize("unknown", [False, True])
def test_final_state_retains_unresolved_children(target, unknown):
    run = _run("RUNNING", unknown=unknown)
    mark_terminal(run, target, None, NOW)
    assert run.status == ("NEEDS_ATTENTION" if unknown else target)
    assert run.failure_code == ("UNKNOWN_OUTCOME" if unknown else None)
    assert not run.resume_pending and run.waiting_approval_id is None
    assert run.completed_at == NOW and run.execution_owner == "owner"
    assert has_unknown_delegation(run) is unknown


def test_reconcile_may_not_reopen_an_unresolved_child():
    run = _run("NEEDS_ATTENTION", unknown=True)
    apply_approval_state(
        run,
        status="WAITING_APPROVAL",
        failure_code=None,
        waiting_approval_id=uuid4(),
        resume_pending=True,
        completed_at=None,
    )
    assert run.status == "NEEDS_ATTENTION"
    assert run.failure_code == "UNKNOWN_OUTCOME"
    assert not run.resume_pending and run.waiting_approval_id is None


@pytest.mark.parametrize(
    ("initial", "claimed", "force", "unknown", "target"),
    [
        ("WAITING_APPROVAL", False, False, False, "CANCELLED"),
        ("WAITING_APPROVAL", False, False, True, "NEEDS_ATTENTION"),
        ("RUNNING", True, False, False, "CANCEL_REQUESTED"),
        ("SUCCEEDED", True, False, False, "NEEDS_ATTENTION"),
        ("RUNNING", True, True, False, "NEEDS_ATTENTION"),
        ("CANCEL_REQUESTED", False, True, True, "NEEDS_ATTENTION"),
        ("NEEDS_ATTENTION", False, True, False, "NEEDS_ATTENTION"),
    ],
)
def test_cancellation_does_not_discard_unconfirmed_effects(
    initial, claimed, force, unknown, target
):
    run = _run(initial, unknown=unknown)
    request_cancel(run, claimed=claimed, force=force, now=NOW)
    assert run.status == target
    if unknown:
        assert run.failure_code == "UNKNOWN_OUTCOME"
    if claimed and target == "NEEDS_ATTENTION":
        assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"


@pytest.mark.parametrize(
    ("receipt", "pending"),
    [
        ({"attempt_status": "UNKNOWN"}, True),
        ({"attempt_status": "CANCELLED"}, True),
        ({"attempt_status": "FAILED", "dispatch_uncertain": True}, True),
        ({"attempt_status": "FAILED"}, False),
        ({"attempt_status": "SUCCEEDED"}, False),
    ],
)
def test_reconciler_checks_persisted_receipts_when_trace_did_not_observe_them(receipt, pending):
    run = _run("RUNNING")
    run.subtask_checkpoints["results"]["child"]["receipts"] = [receipt]
    mark_terminal(run, "SUCCEEDED", None, NOW)
    assert run.status == ("NEEDS_ATTENTION" if pending else "SUCCEEDED")


@pytest.mark.parametrize("source,unknown", [("research_subagent", True), ("main", False)])
def test_uncheckpointed_child_receipt_blocks_a_new_wait(source, unknown):
    usage = [{"source": source, "dispatch_uncertain": True}]
    assert has_unknown_delegation(_run("RUNNING"), usage) is unknown
