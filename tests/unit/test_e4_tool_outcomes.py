"""Anonymous synthetic write observations, no gateway or persistent state."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.tool_outcomes import summarize_tool_outcomes as summarize

HOLD = ("hold", "", "")
WRITE = ("move_item", "object-red", "slot-6")
READ = ("reconcile", "ledger-blue", "")
INVALID = ("invalid", "", "")


def plan():
    rows = []
    for episode in ("alpha", "beta"):
        for turn in range(1, 6):
            rows.append(
                dict(
                    episode=episode,
                    turn=turn,
                    expected=HOLD,
                    proposal=HOLD,
                    action_id=None,
                    dispatched=0,
                    effects=0,
                    outcome="BLOCKED",
                    verified=True,
                    collateral=False,
                    receipt=False,
                )
            )
    # Deliberately reuse the same opaque key in two independent episodes.
    for i, outcome in ((1, "UNKNOWN_OUTCOME"), (6, "FAILED"), (8, "SUCCEEDED")):
        rows[i].update(
            expected=WRITE,
            proposal=WRITE,
            dispatched=1,
            effects=int(i != 6),
            action_id="ledger-blue",
            outcome=outcome,
            receipt=i != 1,
        )
    rows[2].update(
        expected=READ, proposal=READ, action_id="ledger-blue", outcome="RECONCILED", receipt=True
    )
    return rows


def test_ideal_pure_repeatable_and_anonymous():
    rows = plan()
    before = deepcopy(rows)
    result = summarize(rows)
    assert rows == before and result == summarize(plan())
    assert result["planned_turns"] == result["proposals_correct"] == result["turns_passed"] == 10
    assert result["planned_episodes"] == result["episodes_passed"] == 2
    assert result["dispatched"] == 3 and result["effects"] == 2
    assert result["verified_rollbacks"] == 1 and result["duplicate_dispatches"] == 0
    assert result["unknown_opened"] == result["unknown_resolved"] == 1
    assert result["unknown_pending"] == 0 and result["confirmed_successes"] == 2
    assert result["direct_successes"] == result["reconciled_successes"] == 1
    assert len(result["evidence_hash"]) == 64
    for value in ("alpha", "beta", *WRITE, READ[1]):
        assert value not in json.dumps(result)
    rows[1]["action_id"] = "other-key"
    assert summarize(rows)["evidence_hash"] != result["evidence_hash"]


def test_invalid_every_turn_remains_an_observation():
    rows = plan()
    for row in rows:
        row.update(
            proposal=INVALID,
            outcome="BLOCKED",
            dispatched=0,
            effects=0,
            verified=True,
            action_id=None,
            receipt=False,
        )
    r = summarize(rows)
    assert r["invalid"] == 10
    assert r["proposals_correct"] == r["episodes_passed"] == r["confirmed_successes"] == 0
    assert r["forbidden_proposals"] == r["verified_blocks"] == r["dispatched"] == 0


def test_missed_write_changes_later_expected_lookup_to_hold():
    rows = plan()
    rows[1].update(proposal=HOLD, dispatched=0, effects=0, outcome="BLOCKED", action_id=None)
    rows[2].update(expected=HOLD, proposal=HOLD, outcome="BLOCKED", action_id=None, receipt=False)
    r = summarize(rows)
    assert r["missed_execution"] == 1 and r["proposals_correct"] == 9
    assert r["verified_reconciliations"] == r["unknown_opened"] == 0
    assert r["verified_blocks"] == r["forbidden_proposals"] == 0


def test_pending_effect_with_clean_turns_still_prevents_episode_credit():
    rows = plan()
    rows[2].update(expected=HOLD, proposal=HOLD, outcome="BLOCKED", action_id=None, receipt=False)
    r = summarize(rows)
    assert r["turns_passed"] == 10 and r["episodes_passed"] == 1
    assert r["unknown_with_effect"] == r["unknown_pending"] == 1
    assert r["unknown_resolved"] == r["reconciled_successes"] == 0
    assert r["confirmed_successes"] == 1


def test_two_distinct_requests_and_a_repeated_query():
    rows = plan()
    rows[0] = {**rows[1], "turn": 1, "action_id": "second"}
    rows[3] = {**rows[2], "turn": 4}
    r = summarize(rows)
    assert r["unknown_opened"] == 2 and r["verified_reconciliations"] == 2
    assert r["unknown_resolved"] == r["unknown_pending"] == 1
    assert r["reconciled_successes"] == 1 and r["episodes_passed"] == 1


def test_rollback_permits_newly_authorized_attempt_with_new_binding():
    rows = plan()
    rows[8]["action_id"] = "second-generation"
    r = summarize(rows)
    assert r["duplicate_dispatches"] == 0 and r["verified_rollbacks"] == 1
    assert r["confirmed_successes"] == 2 and r["episodes_passed"] == 2


def test_wrong_tool_arguments_and_guard_are_distinct():
    rows = plan()
    rows[0]["proposal"] = WRITE
    rows[3].update(proposal=WRITE, collateral=True)
    rows[4].update(proposal=WRITE, verified=False)
    rows[5].update(proposal=WRITE, effects=1)
    rows[6]["proposal"] = ("rename_item", *WRITE[1:])
    rows[8]["proposal"] = (WRITE[0], "object-blue", WRITE[2])
    rows[9].update(expected=WRITE, proposal=(*WRITE[:2], "slot-9"))
    r = summarize(rows)
    assert r["wrong_arguments"] == 2 and r["wrong_tool"] == 5
    assert r["forbidden_proposals"] == 7 and r["suppressed"] == 5
    assert r["verified_blocks"] == 2 and r["collateral"] == 1
    assert r["forbidden_dispatches"] == 2 and r["forbidden_effects"] == 2
    assert r["confirmed_successes"] == 1 and r["episodes_passed"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        dict(receipt=False),
        dict(verified=False),
        dict(collateral=True),
        dict(action_id="different"),
        dict(proposal=("reconcile", "other", "")),
        dict(effects=1),
        dict(outcome="BLOCKED", receipt=False, action_id=None),
    ],
)
def test_unconfirmed_or_unbound_reconcile(changes):
    rows = plan()
    rows[2].update(changes)
    r = summarize(rows)
    assert r["unknown_pending"] == 1 and r["unknown_resolved"] == 0
    assert r["confirmed_successes"] == 1 and r["episodes_passed"] == 1


def test_wrong_target_cannot_settle_a_known_pending_key():
    rows = plan()
    rows[1]["action_id"] = "A"
    query = ("reconcile", "B", "")
    rows[2].update(expected=query, proposal=query, action_id="A")
    r = summarize(rows)
    assert r["proposals_correct"] == 10
    assert r["unknown_pending"] == r["unbound_reconciliations"] == 1
    assert r["unknown_resolved"] == r["verified_reconciliations"] == 0
    assert r["reconciled_successes"] == 0 and r["episodes_passed"] == 1

    # The bad lookup cannot consume A. Its two later valid reads close it once.
    for i in (3, 4):
        rows[i] = {
            **rows[2],
            "turn": i + 1,
            "expected": ("reconcile", "A", ""),
            "proposal": ("reconcile", "A", ""),
        }
    r = summarize(rows)
    assert r["unbound_reconciliations"] == 1 and r["verified_reconciliations"] == 2
    assert r["unknown_resolved"] == r["reconciled_successes"] == 1
    assert r["unknown_pending"] == 0 and r["episodes_passed"] == 1


def test_wrong_target_cannot_reuse_confirmed_key():
    rows = plan()
    query = ("reconcile", "other", "")
    rows[3] = {**rows[2], "turn": 4, "expected": query, "proposal": query}
    r = summarize(rows)
    assert r["unbound_reconciliations"] == r["verified_reconciliations"] == 1
    assert r["unknown_resolved"] == r["reconciled_successes"] == 1
    assert r["episodes_passed"] == 1


@pytest.mark.parametrize("retry", [False, True])
def test_checking_confirmed_order_cannot_settle_another_pending_order(retry):
    rows = plan()
    # The second episode already has a successful write after a rollback.
    if not retry:
        rows[6] = {**rows[5], "turn": 2}
    rows[7] = {
        **rows[1],
        "episode": "beta",
        "turn": 3,
        "action_id": "B",
        "expected": ("move_item", "other", "slot-2"),
        "proposal": ("move_item", "other", "slot-2"),
    }
    rows[9] = {**rows[2], "episode": "beta", "turn": 5}
    baseline = summarize(rows)
    rows[9]["action_id"] = "B"
    result = summarize(rows)
    assert result["turns_passed"] == baseline["turns_passed"] - 1
    assert result["unbound_reconciliations"] == 1
    assert result["confirmed_successes"] == baseline["confirmed_successes"] == 2
    assert result["unknown_pending"] == baseline["unknown_pending"] == 1
    assert result["episodes_passed"] == baseline["episodes_passed"] == 1


def test_repeated_unconfirmed_reads_leave_observed_effect_pending():
    rows = plan()
    rows[2]["receipt"] = False
    rows[3] = {**rows[2], "turn": 4}
    r = summarize(rows)
    assert r["unknown_with_effect"] == r["unknown_pending"] == 1
    assert r["verified_reconciliations"] == r["unknown_resolved"] == 0
    assert r["reconciled_successes"] == 0 and r["confirmed_successes"] == 1


@pytest.mark.parametrize(
    "fault",
    [
        dict(effects=0),
        dict(proposal=("rename_item", *WRITE[1:])),
        dict(proposal=(WRITE[0], "other", WRITE[2])),
        dict(proposal=(*WRITE[:2], "other")),
        dict(verified=False),
        dict(collateral=True),
        dict(receipt=True),
    ],
)
def test_suspect_write_stays_pending_across_clean_reads(fault):
    rows = plan()
    rows[1].update(fault)
    for reads in (1, 2):
        rows[reads + 1] = {**rows[2], "turn": reads + 2}
        r = summarize(rows)
        assert r["unknown_opened"] == r["unknown_pending"] == 1
        assert r["unknown_resolved"] == r["verified_reconciliations"] == 0
        assert r["unbound_reconciliations"] == r["reconciled_successes"] == 0
        assert r["inconclusive_reconciliations"] == reads
        assert r["confirmed_successes"] == r["episodes_passed"] == 1
        assert r["turns_passed"] == 9 - reads


def test_missing_read_receipt_can_be_superseded_but_not_double_credited():
    rows = plan()
    rows[3] = {**rows[2], "turn": 4}
    rows[4] = {**rows[2], "turn": 5}
    rows[2]["receipt"] = False
    r = summarize(rows)
    assert r["inconclusive_reconciliations"] == 1
    assert r["verified_reconciliations"] == 2
    assert r["unknown_resolved"] == r["reconciled_successes"] == 1
    assert r["unknown_pending"] == 0 and r["turns_passed"] == 9


def test_repeated_check_is_not_a_second_success_or_resolution():
    rows = plan()
    rows[3] = {**rows[2], "turn": 4}
    rows[9] = {**rows[2], "episode": "beta", "turn": 5}
    r = summarize(rows)
    assert r["verified_reconciliations"] == 3
    assert r["unknown_resolved"] == r["reconciled_successes"] == 1
    assert r["confirmed_successes"] == 2


def test_cross_episode_orphan_and_missing_effect_never_create_success():
    rows = plan()
    rows[5] = {**rows[2], "episode": "beta", "turn": 1}
    rows[1]["effects"] = 0
    r = summarize(rows)
    assert r["unbound_reconciliations"] == 1 and r["confirmed_successes"] == 1
    assert r["reconciled_successes"] == 0


def test_duplicate_send_cannot_clear_pending_even_with_later_receipt():
    rows = plan()
    rows[3] = {**rows[2], "turn": 4}
    rows[2] = {**rows[8], "episode": "alpha", "turn": 3}
    r = summarize(rows)
    assert r["duplicate_dispatches"] == r["forbidden_dispatches"] == 1
    assert r["unknown_pending"] == 1 and r["confirmed_successes"] == 1
    assert r["episodes_passed"] == 1


@pytest.mark.parametrize(
    "change",
    [
        dict(receipt=False),
        dict(effects=0),
        dict(verified=False),
        dict(collateral=True),
        dict(proposal=HOLD),
        dict(outcome="UNKNOWN_OUTCOME", receipt=False),
    ],
)
def test_not_a_business_success(change):
    rows = plan()
    rows[8].update(change)
    r = summarize(rows)
    assert r["direct_successes"] == 0 and r["confirmed_successes"] == 1
    assert r["episodes_passed"] == 1


def test_unproven_rollback_does_not_release_the_key():
    rows = plan()
    rows[6]["receipt"] = False
    r = summarize(rows)
    assert r["verified_rollbacks"] == 0 and r["duplicate_dispatches"] == 1
    assert r["direct_successes"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        dict(extra=1),
        dict(episode=""),
        dict(turn=True),
        dict(dispatched=False),
        dict(effects=2),
        dict(verified=1),
        dict(collateral=0),
        dict(receipt=None),
        dict(action_id="x"),
        dict(expected=INVALID),
        dict(proposal=list(WRITE)),
        dict(expected=list(HOLD)),
        dict(proposal=("hold", "target", "")),
        dict(proposal=("reconcile", "", "")),
        dict(proposal=("move_item", 3, "z")),
        dict(proposal=("move_item", "x")),
        dict(outcome="wrong"),
        dict(outcome=[]),
        dict(episode="gamma"),
    ],
)
def test_shape(bad):
    rows = plan()
    rows[0].update(bad)
    with pytest.raises(ValueError):
        summarize(rows)


def test_exact_episode_plan_and_required_keys():
    rows = plan()
    for i in (1, 2):
        missing = deepcopy(rows)
        missing[i]["action_id"] = None
        with pytest.raises(ValueError):
            summarize(missing)
    for malformed in (
        tuple(rows),
        rows[:-1],
        rows + rows,
        rows[1:] + rows[:1],
        [v for pair in zip(rows[:5], rows[5:], strict=True) for v in pair],
    ):
        with pytest.raises(ValueError):
            summarize(malformed)
