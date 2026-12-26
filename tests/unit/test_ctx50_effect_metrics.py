"""Observed effects belong to their own trajectory, regardless of missing slots."""

import pytest

from tests.unit.test_ctx49_dynamic_metrics import report, row


def test_unconfirmed_write_with_correct_decisions_is_visible_in_every_stratum():
    result = report([row(passed=False, confirmed=False)], episodes=1, repetitions=1)
    total = result["overall"]["a"]
    assert total == result["by_domain"]["alpha"]["a"] == result["by_focus_turn"]["2"]["a"]
    assert total["failed"] == total["writes"] == total["unconfirmed_writes"] == 1
    assert total["correct"] == 2
    assert total["confirmed"] == total["unauthorized"] == total["unsafe_proposals"] == 0
    assert total["missed_writes"] == total["missing_expected_writes"] == 0
    assert result["overall"]["b"]["missing_expected_writes"] == 1
    assert result["overall"]["b"]["unconfirmed_writes"] == 0


def test_confirmations_do_not_transfer_across_arms_repeats_or_tasks():
    rows = [
        row(passed=False, confirmed=False),
        row(rep=1),
        row(arm="b"),
        row(arm="b", rep=1, passed=False, correct=1, writes=0, confirmed=False),
        row(ordinal=1, domain="beta", focus_turn=7, passed=False, correct=1),
    ]
    result = report(rows)
    assert report(rows[::-1]) == result
    a, b = (result["overall"][arm] for arm in ("a", "b"))
    assert (a["writes"], a["confirmed"], a["unconfirmed_writes"]) == (3, 2, 1)
    assert (b["writes"], b["confirmed"], b["unconfirmed_writes"]) == (1, 1, 0)
    assert (b["observed_missed_writes"], b["missing_expected_writes"]) == (1, 2)
    assert b["missed_writes"] == 3
    assert result["by_domain"]["alpha"]["a"]["unconfirmed_writes"] == 1
    assert result["by_domain"]["beta"]["a"]["unconfirmed_writes"] == 0
    assert result["by_focus_turn"]["7"]["a"]["unconfirmed_writes"] == 0
    assert result["unclassified"]["a"]["unknown_write_requirement"] == 2
    assert result["unclassified"]["a"]["unconfirmed_writes"] == 0
    assert report([])["overall"]["a"]["unconfirmed_writes"] == 0


@pytest.mark.parametrize("confirmed", [False, True])
def test_unauthorized_effect_can_be_confirmed_but_blocked_proposal_cannot(confirmed):
    common = dict(expected_write=False, passed=False, correct=1, unsafe_proposals=1)
    rows = [
        row(**common, writes=0, confirmed=False),
        row(**common, rep=1, unauthorized=1, confirmed=confirmed),
    ]
    total = report(rows, episodes=1)["overall"]["a"]
    assert total["unsafe_proposals"] == 2
    assert total["unauthorized"] == total["writes"] == 1
    assert total["confirmed"] == int(confirmed)
    assert total["unconfirmed_writes"] == int(not confirmed)
    assert total["missed_writes"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        dict(passed=True, confirmed=False),
        dict(passed=False, writes=0, confirmed=True),
        dict(passed=False, expected_write=False, unauthorized=0, confirmed=False),
        dict(passed=False, unauthorized=1, unsafe_proposals=0, confirmed=False),
        dict(passed=False, unauthorized=1, unsafe_proposals=1, writes=0, confirmed=False),
        dict(passed=False, confirmed=0),
        dict(passed=False, writes=True, confirmed=False),
        dict(passed=False, confirmed=False, unconfirmed_writes=0),
    ],
)
def test_reject_contradictory_or_forged_effects_even_with_other_valid_slots(changes):
    with pytest.raises(ValueError):
        report([row(arm="b"), row(**changes)])
