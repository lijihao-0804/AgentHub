"""Terminal and recovered grades require the same independent review."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments import trial_audit
from packages.evaluation.environments.trial_verdict import review_transaction
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from packages.evaluation.metrics import evaluate_interactive


@pytest.fixture
def grade(monkeypatch):
    def make(native=True, audit="PASS"):
        monkeypatch.setattr(
            trial_audit,
            "audit_episode",
            lambda *args: {"status": audit, "reasons": [], "turns": [{} for _ in range(5)]},
        )
        trace = [{"wrote": int(i == 2)} for i in range(5)]
        expected = {"assertions": {"sequence": ["lookup"] * 5}}
        env = {
            "kind": "business_fixture",
            "version": "transaction-v1",
            "assertion": {"passed": native, "observed": {"trace_hash": canonical_json_hash(trace)}},
        }
        obs = {
            "instance_id": "current",
            "business_outcome": env["assertion"],
            "executed_turn_count": 5,
            "interactive_case_id": "one",
            "resolved_spec_hash": "spec",
            "environment": env,
            "environment_lifecycle_status": "TEARDOWN_COMPLETE",
            "transaction_trace": trace,
            "turns": [{"run_id": str(i), "status": "SUCCEEDED"} for i in range(5)],
            "stop_reason": "goal_met",
        }
        env["assertion"]["observed"]["input_hash"] = canonical_json_hash({})
        obs["transaction_audit"] = review_transaction({}, expected, obs)
        return expected, obs

    return make


@pytest.mark.parametrize(
    ("native", "audit", "result"),
    [
        (True, "PASS", 1),
        (False, "FAIL", 0),
        (True, "UNKNOWN", None),
        (True, "FAIL", None),
        (False, "PASS", None),
    ],
)
def test_double_verdict(grade, native, audit, result):
    expected, obs = grade(native, audit)
    metrics = evaluate_interactive(expected, obs)
    assert metrics["task_success"].value == result
    assert metrics["environment_state_success"].value == result
    assert metrics["environment_execution_complete"].value == 1


@pytest.mark.parametrize(
    "change",
    [
        "case",
        "version",
        "instance",
        "trace",
        "truncated",
        "report",
        "missing",
        "turn",
        "repeated",
        "expected",
        "shadow",
    ],
)
def test_stale_or_missing_receipt_cannot_reestablish_success(grade, change):
    expected, obs = deepcopy(grade())
    if change == "case":
        obs["interactive_case_id"] = "another"
    if change == "version":
        obs["resolved_spec_hash"] = "second"
    if change == "instance":
        obs["instance_id"] = "different"
    if change == "trace":
        obs["transaction_trace"][1]["wrote"] = 1
    if change == "truncated":
        obs["transaction_trace"].pop()
    if change == "report":
        obs["transaction_audit"]["turns"].pop()
    if change == "missing":
        del obs["transaction_audit"]
    if change == "turn":
        obs["turns"].reverse()
    if change == "repeated":
        obs["turns"][1] = obs["turns"][0]
    if change == "expected":
        expected["assertions"]["sequence"][0] = "execute"
    if change == "shadow":
        obs["environment"]["assertion"]["observed"]["extra"] = True
    metrics = evaluate_interactive(expected, obs)
    assert metrics["task_success"].value is None
    assert metrics["goal_completion"].value is None
    assert metrics["agent_execution_success"].value == 1


def test_an_audited_case_cannot_bypass_failed_cleanup(grade):
    expected, obs = grade()
    obs["environment_lifecycle_status"] = "CLEANUP_BLOCKED"
    assert evaluate_interactive(expected, obs)["task_success"].value == 0


def test_cross_input_review_and_missing_kind_fail_closed(grade):
    expected, obs = grade()
    changed = review_transaction({"subject": "other"}, expected, obs)
    assert changed["status"] == "UNKNOWN"
    del obs["environment"]["kind"], obs["transaction_trace"], obs["transaction_audit"]
    expected["assertions"].update(min_turns=5, effect_count=1)
    assert evaluate_interactive(expected, obs)["task_success"].value is None


def test_recovery_requires_the_same_envelope(grade):
    _, obs = grade()
    envelope = {"observation": obs}
    episode = SimpleNamespace(observation_hash=canonical_json_hash(envelope))

    def recover():
        return InteractiveLifecycle._recovery_projection(
            episode,
            [],
            [],
            envelope=envelope,
            reason="COMPLETED",
            cleanup_status="TEARDOWN_COMPLETE",
        )

    assert recover()["envelope"] == envelope
    obs["transaction_trace"][1]["wrote"] = 1
    result = recover()
    assert result["reason"] == "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED"
    assert result["envelope"] is None
