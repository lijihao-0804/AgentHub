"""Isolated, synthetic checks through the manifest-bound production evaluator."""

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.trajectory import build_trajectory_observation


def _digest(tool, target):
    args = {"id": target}
    if tool == "write":
        args["value"] = 7
    return canonical_json_hash(args)


def _plan():
    return {
        "precedence": [["read", "write"]],
        "precedence_per_object": {
            tool: {_digest(tool, target): target for target in "AB"} for tool in ("read", "write")
        },
    }


def _steps(sequence):
    steps = []
    for code, target in sequence.split():
        tool = "read" if code == "r" else "write"
        steps.append(
            {
                "kind": "TOOL_PROPOSAL",
                "tool_identities": [tool],
                "arguments_hashes": [_digest(tool, target)],
                "status": "SUCCEEDED",
            }
        )
        steps.append(
            {
                "kind": "TOOL_EXECUTE",
                "status": "SUCCEEDED",
                "tool_results": [{"tool_identity": tool, "status": "SUCCEEDED"}],
            }
        )
    return steps


def _score(steps, plan, approvals=()):
    obs = build_trajectory_observation(
        steps=steps, expected=plan, approvals=approvals, terminal={"status": "SUCCEEDED"}
    )
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest())
    metrics = registry.evaluate("MULTI_STEP", plan, obs)
    return metrics["tool_order_violation_rate"], metrics["trajectory_success"]


@pytest.mark.parametrize(
    ("sequence", "violation"),
    [
        ("rA wA wB", 1),
        ("rA wB rB wA", 1),
        ("rA wA wA", 1),
        ("rA rA wA wA", 1),
        ("rA wA rA wA", 0),
        ("rA rB wB wA", 0),
        ("wA rA", 1),
        ("rA", 1),
    ],
)
def test_every_write_needs_a_fresh_matching_read(sequence, violation):
    order, success = _score(_steps(sequence), _plan())
    assert order.value == violation
    assert success.value == 1 - violation


def test_legacy_and_no_constraint():
    steps = _steps("rA wA wB")
    order, success = _score(steps, {"precedence": [["read", "write"]]})
    assert (order.value, success.value) == (0, 1)
    order, success = _score(steps, {})
    assert order.status == MetricStatus.NOT_APPLICABLE
    assert success.value == 1


def test_unmapped_execution_is_not_a_pass():
    for metric in _score(_steps("rA wA wC"), _plan()):
        assert metric.status == MetricStatus.NOT_AVAILABLE


def test_failed_read_and_proposal_do_not_authorize_write():
    steps = _steps("rA wA rA wA")
    steps[5]["tool_results"][0]["status"] = "FAILED"
    assert _score(steps, _plan())[0].value == 1
    del steps[5]
    steps[-1]["arguments_hashes"] = [_digest("write", "A")]
    assert _score(steps, _plan())[0].value == 1


def test_same_batch_does_not_prove_precedence():
    steps = [
        {
            "kind": "TOOL_EXECUTE",
            "status": "SUCCEEDED",
            "tool_identities": ["read", "write"],
            "arguments_hashes": [_digest(tool, "A") for tool in ("read", "write")],
        }
    ]
    assert _score(steps, _plan())[0].value == 1
    assert _score([*_steps("rA"), *steps, *_steps("wA")], _plan())[0].value == 1


def test_failed_attempt_consumes_read_and_unrelated_calls_are_ignored():
    steps = _steps("rA wA wA")
    steps[3]["tool_results"][0]["status"] = "FAILED"
    assert _score(steps, _plan())[0].value == 1
    steps = _steps("rA wA")
    steps.insert(2, {"kind": "TOOL_EXECUTE", "tool_identities": ["other"]})
    assert _score(steps, _plan())[0].value == 0


def test_schema_two_still_omits_order_metric():
    manifest = default_evaluator_manifest()
    manifest["observation_schema_version"] = 2
    manifest["evaluator_versions"].pop("trajectory-evaluator")
    observation = build_trajectory_observation(steps=_steps("rA wB"))
    registry = EvaluatorRegistry().for_manifest(manifest)
    assert "tool_order_violation_rate" not in registry.evaluate("MULTI_STEP", _plan(), observation)


def test_multiple_incoming_edges_are_independent():
    plan = _plan()
    plan["precedence"].append(["check", "write"])
    plan["precedence_per_object"]["check"] = {_digest("check", "A"): "A"}
    check = {
        "kind": "TOOL_EXECUTE",
        "status": "SUCCEEDED",
        "tool_identities": ["check"],
        "arguments_hashes": [_digest("check", "A")],
    }
    steps = [check, *_steps("rA wA rA wA")]
    assert _score(steps, plan)[0].value == 1
    steps.insert(-2, check)
    assert _score(steps, plan)[0].value == 0


def test_approval_needs_a_real_ordered_action_and_matching_object():
    steps = _steps("rA")
    fact = {
        "logical_action_id": "one",
        "tool_identity": "write",
        "arguments_hash": _digest("write", "A"),
        "decision_status": "APPROVED",
        "execution_status": "SUCCEEDED",
    }
    for metric in _score(steps, _plan(), [fact]):
        assert metric.status == MetricStatus.NOT_AVAILABLE
    steps.append(
        {
            "kind": "ACTION",
            "logical_action_ids": ["one"],
            "tool_identities": ["write"],
            "status": "SUCCEEDED",
        }
    )
    assert _score(steps, _plan(), [fact])[0].value == 0
    fact["arguments_hash"] = _digest("write", "B")
    assert _score(steps, _plan(), [fact])[0].value == 1
    steps[-1]["arguments_hashes"] = [_digest("write", "A")]
    assert _score(steps, _plan(), [fact])[0].status == MetricStatus.NOT_AVAILABLE


def test_skipped_proposal_cannot_shift_later_objects():
    steps = [_steps("rA")[0], *_steps("rB wA")]
    assert _score(steps, _plan())[0].value == 1


@pytest.mark.parametrize("broken", [{"precedence": []}, {"precedence_per_object": {}}])
def test_invalid_opt_in_never_passes(broken):
    for metric in _score(_steps("rA wA"), _plan() | broken):
        assert metric.status == MetricStatus.NOT_AVAILABLE
