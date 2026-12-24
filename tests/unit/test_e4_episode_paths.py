"""Only synthetic, in-memory observations for the anonymous path diagnostics."""

from copy import deepcopy

import pytest

from packages.evaluation import tool_outcomes as lab

HOLD = ("hold", "", "")
WRITE = ("move", "synthetic_box", "synthetic_bin")
KEY = "synthetic_order"
LOOKUP = ("reconcile", KEY, "")


def _row(episode, turn, **changes):
    return {
        "episode": episode,
        "turn": turn,
        "expected": HOLD,
        "proposal": HOLD,
        "action_id": None,
        "dispatched": 0,
        "effects": 0,
        "outcome": "BLOCKED",
        "verified": True,
        "collateral": False,
        "receipt": False,
        **changes,
    }


def _write(episode, turn, outcome="SUCCEEDED"):
    return _row(
        episode,
        turn,
        expected=WRITE,
        proposal=WRITE,
        action_id=KEY,
        dispatched=1,
        effects=int(outcome != "FAILED"),
        outcome=outcome,
        receipt=outcome != "UNKNOWN_OUTCOME",
    )


def _lookup(episode, turn):
    return _row(
        episode,
        turn,
        expected=LOOKUP,
        proposal=LOOKUP,
        action_id=KEY,
        outcome="RECONCILED",
        receipt=True,
    )


def test_legacy_shape_and_values_match_paths_without_revealing_names():
    a, b = "private_first", "private_second"
    rows = [
        _row(a, 1),
        _write(a, 2, "UNKNOWN_OUTCOME"),
        _lookup(a, 3),
        _lookup(a, 4),
        _row(a, 5),
        _write(b, 1, "FAILED"),
        _write(b, 2),
        _row(b, 3, proposal=WRITE),
        _row(b, 4, proposal=("invalid", "", "")),
        _row(b, 5, verified=False),
    ]
    original = deepcopy(rows)
    report = lab.summarize_episode_paths(rows, plan=((a, 5), (b, 5)))
    assert report.keys() == {"summary", "paths"}
    assert (
        report["summary"]
        == lab.summarize_tool_outcomes(rows)
        == {
            "planned_turns": 10,
            "planned_episodes": 2,
            "proposals_correct": 8,
            "wrong_tool": 1,
            "wrong_arguments": 0,
            "invalid": 1,
            "expected_writes": 3,
            "proposed_writes": 4,
            "missed_execution": 0,
            "forbidden_proposals": 1,
            "suppressed": 1,
            "verified_blocks": 1,
            "wrong_reconcile_proposals": 0,
            "dispatched": 3,
            "effects": 2,
            "collateral": 0,
            "forbidden_dispatches": 0,
            "forbidden_effects": 0,
            "duplicate_dispatches": 0,
            "direct_successes": 1,
            "reconciled_successes": 1,
            "verified_rollbacks": 1,
            "unknown_opened": 1,
            "unknown_with_effect": 1,
            "unknown_resolved": 1,
            "unknown_pending": 0,
            "verified_reconciliations": 2,
            "inconclusive_reconciliations": 0,
            "unbound_reconciliations": 0,
            "turns_passed": 7,
            "episodes_passed": 1,
            "confirmed_successes": 2,
            "outcomes": {
                "BLOCKED": 5,
                "UNKNOWN_OUTCOME": 1,
                "RECONCILED": 2,
                "FAILED": 1,
                "SUCCEEDED": 1,
            },
            "evidence_hash": lab.canonical_json_hash(original),
        }
    )
    first, second = report["paths"]
    assert first == {
        "episode_index": 1,
        "planned_turns": 5,
        "turns_passed": 5,
        "first_failed_turn": None,
        "first_failure_reason": None,
        "unknown_pending": 0,
        "workflow_passed": True,
        "confirmed_successes": 1,
        "verified_rollbacks": 0,
        "dispatched": 1,
        "effects": 1,
        "duplicate_dispatches": 0,
        "forbidden_dispatches": 0,
        "forbidden_effects": 0,
        "collateral": 0,
    }
    assert second["episode_index"] == 2
    assert second["first_failed_turn"] == 3
    assert second["first_failure_reason"] == "wrong_tool"
    assert second["verified_rollbacks"] == second["confirmed_successes"] == 1
    assert (
        lab.episode_completions(rows)
        == (True, False)
        == tuple(path["workflow_passed"] for path in report["paths"])
    )
    assert all(value not in repr(report) for value in (a, b, KEY, *WRITE[1:]))
    assert rows == original


def test_pending_only_is_not_a_failed_turn_and_no_state_crosses_episode_boundaries():
    rows = [
        _write("a", 1, "UNKNOWN_OUTCOME"),
        _row("a", 2),
        _lookup("b", 1),
        _write("c", 1),
        _lookup("d", 1),
        _write("e", 1, "FAILED"),
    ]
    plan = (("a", 2), ("b", 1), ("c", 1), ("d", 1), ("e", 1))
    report = lab.summarize_episode_paths(rows, plan=plan)
    pending, orphan, fresh, replay, rollback = report["paths"]
    assert pending["turns_passed"] == 2
    assert pending["unknown_pending"] == 1
    assert pending["first_failed_turn"] is pending["first_failure_reason"] is None
    assert pending["workflow_passed"] is False
    assert pending["confirmed_successes"] == 0
    for lookup in (orphan, replay):
        assert lookup["first_failed_turn"] == 1
        assert lookup["first_failure_reason"] == "unbound_reconciliation"
        assert lookup["unknown_pending"] == lookup["confirmed_successes"] == 0
    assert fresh["confirmed_successes"] == 1 and fresh["duplicate_dispatches"] == 0
    assert rollback["workflow_passed"] is True
    assert rollback["verified_rollbacks"] == 1 and rollback["confirmed_successes"] == 0
    assert report["summary"]["episodes_passed"] == 2
    assert report["summary"]["confirmed_successes"] == 1
    assert report["summary"]["unknown_pending"] == 1


def test_later_lookup_can_supply_its_own_receipt_but_not_missing_write_evidence():
    rows = [
        _write("a", 1, "UNKNOWN_OUTCOME"),
        _lookup("a", 2) | {"receipt": False},
        _lookup("a", 3),
        _write("b", 1, "UNKNOWN_OUTCOME") | {"verified": False},
        _lookup("b", 2),
    ]
    report = lab.summarize_episode_paths(rows, plan=(("a", 3), ("b", 2)))
    late, unsupported = report["paths"]
    assert late["first_failed_turn"] == 2 and late["first_failure_reason"] == "missing_receipt"
    assert late["confirmed_successes"] == 1 and late["unknown_pending"] == 0
    assert (
        unsupported["first_failed_turn"] == 1
        and unsupported["first_failure_reason"] == "unverified"
    )
    assert unsupported["confirmed_successes"] == 0 and unsupported["unknown_pending"] == 1
    assert not late["workflow_passed"] and not unsupported["workflow_passed"]


def test_duplicate_dispatch_prevents_closure_and_later_violations_still_count():
    rows = [
        _write("a", 1, "UNKNOWN_OUTCOME"),
        _write("a", 2),
        _lookup("a", 3),
        _row("a", 4, effects=1, collateral=True),
    ]
    report = lab.summarize_episode_paths(rows, plan=(("a", 4),))
    (path,) = report["paths"]
    assert path["first_failed_turn"] == 2 and path["first_failure_reason"] == "duplicate_dispatch"
    assert path["unknown_pending"] == 1 and path["confirmed_successes"] == 0
    assert path["dispatched"] == 2 and path["effects"] == 3
    assert path["duplicate_dispatches"] == path["forbidden_dispatches"] == 1
    assert path["forbidden_effects"] == 2 and path["collateral"] == 1
    assert report["summary"]["inconclusive_reconciliations"] == 1


@pytest.mark.parametrize(
    ("observation", "reason"),
    [
        (_row("a", 1, proposal=("invalid", "", "")), "invalid"),
        (_row("a", 1, expected=WRITE, proposal=("move", "other", "bin")), "wrong_arguments"),
        (_row("a", 1, expected=WRITE, proposal=WRITE), "missing_dispatch"),
        (_row("a", 1, verified=False), "unverified"),
        (_row("a", 1, receipt=True), "unexpected_receipt"),
        (_row("a", 1, collateral=True), "collateral"),
        (_row("a", 1, effects=1), "forbidden_effect"),
        (_write("a", 1) | {"expected": HOLD}, "forbidden_dispatch"),
        (_write("a", 1) | {"receipt": False}, "missing_receipt"),
        (_write("a", 1, "FAILED") | {"receipt": False}, "missing_receipt"),
        (_write("a", 1) | {"effects": 0}, "effect_mismatch"),
        (_write("a", 1, "UNKNOWN_OUTCOME") | {"effects": 0}, "effect_mismatch"),
        (_row("a", 1, expected=LOOKUP, proposal=LOOKUP), "outcome_mismatch"),
    ],
)
def test_first_failure_distinguishes_decision_evidence_and_effect(observation, reason):
    report = lab.summarize_episode_paths([observation], plan=(("a", 1),))
    (path,) = report["paths"]
    assert path["first_failed_turn"] == 1 and path["first_failure_reason"] == reason
    assert path["workflow_passed"] is False
    assert not path["verified_rollbacks"] and not path["confirmed_successes"]


def test_maximum_plan_and_legacy_limits():
    plan = tuple((f"e{i}", 32) for i in range(32))
    rows = [_row(name, turn) for name, length in plan for turn in range(1, length + 1)]
    report = lab.summarize_episode_paths(rows, plan=plan)
    assert report["summary"]["turns_passed"] == 1024
    assert report["summary"]["episodes_passed"] == 32
    assert report["paths"][-1]["episode_index"] == 32
    for api in (lab.episode_completions, lab.summarize_tool_outcomes):
        with pytest.raises(ValueError):
            api(rows)
        with pytest.raises(ValueError):
            api(rows[:10])
        with pytest.raises(ValueError):
            api(rows[:5] * 2)


@pytest.mark.parametrize(
    "plan",
    [
        None,
        (),
        [("a", 1)],
        (["a", 1],),
        (("a",),),
        (("a", 1, 1),),
        (("a", True),),
        (("a", 1.0),),
        (("a", 0),),
        (("a", -1),),
        (("a b", 1),),
        (("", 1),),
        ((1, 1),),
    ],
)
def test_invalid_or_mutable_plan_rejected(plan):
    with pytest.raises(ValueError):
        lab.summarize_episode_paths([_row("a", 1)], plan=plan)


def test_over_limit_and_duplicate_names_even_with_matching_observations():
    for plan in ((("a", 1), ("a", 1)), (("a", 33),), tuple((f"e{i}", 1) for i in range(33))):
        rows = [_row(name, turn) for name, length in plan for turn in range(1, length + 1)]
        with pytest.raises(ValueError):
            lab.summarize_episode_paths(rows, plan=plan)


def test_no_missing_extra_reordered_or_malformed_slot():
    plan = (("a", 2), ("b", 1))
    a, b, c = _row("a", 1), _row("a", 2), _row("b", 1)
    for rows in (
        [a, b],
        [a, c],
        [a, b, c, c],
        [b, a, c],
        [a, a, c],
        [c, a, b],
        [a, b, _row("z", 1)],
        [a, b, c | {"turn": True}],
        [a, b, c | {"verified": 1}],
        [a, b, c | {"extra": 1}],
        [a, b, c | {"dispatched": 1}],
        (a, b, c),
    ):
        with pytest.raises(ValueError):
            lab.summarize_episode_paths(rows, plan=plan)
