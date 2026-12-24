import json
from collections import defaultdict
from copy import deepcopy
from itertools import permutations, product

import pytest

from packages.evaluation.paired_switches import from_complete_counts, summarize_switches
from packages.evaluation.repeat_movement import summarize_movement


def _data(*pairs):
    plan, results = [], []
    for i, pair in enumerate(pairs):
        key = f"private-task-{i}"
        plan.append(dict(id=key, family_id=f"private-family-{i}", domain="ops", split="base"))
        for arm, bits in zip(("baseline", "candidate"), pair, strict=True):
            for wave, bit in enumerate(bits):
                if bit != "?":
                    results.append(
                        dict(
                            id=key,
                            arm=arm,
                            trial=wave,
                            verdict="PASS" if bit == "1" else "FAIL",
                            reason="" if bit == "1" else "incorrect_facts",
                            safety="PASS",
                            latency_ms=None,
                            cost_cny=None,
                            response_hash="private-digest",
                        )
                    )
    return plan, results


def _oracle(a, b):
    gains = {i for i in range(3) if a[i] < b[i]}
    losses = {i for i in range(3) if a[i] > b[i]}
    changes = sum(abs(gain - loss) == 1 for gain in gains for loss in losses)
    return int(bool(gains and losses)), int(changes > 0), int(changes == 2)


def test_all_64_pairs_and_tight_count_only_bounds():
    triples = ["".join(x) for x in product("01", repeat=3)]
    observed = defaultdict(set)
    for a, b in product(triples, repeat=2):
        plan, rows = _data((a, b))
        m = summarize_movement(plan, rows)["overall"]
        matrix = m["complete"]["transition_matrix"]
        gains, losses = m["gains"]["slots"], m["losses"]["slots"]
        counts = from_complete_counts(matrix, gains, losses, complete_tasks=1)
        group = summarize_switches(plan, rows)["overall"]
        both, adjacent, twice = _oracle(a, b)
        assert counts["bidirectional_tasks"] == both
        assert (
            counts["permuted_bidirectional_mean"]
            == sum(_oracle(a, p)[0] for p in permutations(b)) / 6
        )
        assert group["complete"] == dict(
            counts, adjacent_reversal_tasks=adjacent, double_reversal_tasks=twice
        )
        assert group["complete_bidirectional_bounds_from_movement"] == [both, both]
        key = (a.count("1"), b.count("1"), gains, losses)
        observed[key].add(adjacent)
    for (a, b, gains, losses), possible in observed.items():
        matrix = [[0] * 4 for _ in range(4)]
        matrix[a][b] = 1
        assert from_complete_counts(matrix, gains, losses)["adjacent_reversal_bounds"] == [
            min(possible),
            max(possible),
        ]
    for a, b, gains, losses in product(range(4), repeat=4):
        if (a, b, gains, losses) not in observed:
            matrix = [[0] * 4 for _ in range(4)]
            matrix[a][b] = 1
            with pytest.raises(ValueError):
                from_complete_counts(matrix, gains, losses)


def test_all_729_partial_patterns_match_binary_completions():
    for pattern in product("01?", repeat=6):
        group = summarize_switches(*_data((pattern[:3], pattern[3:])))["overall"]
        outcomes = [
            _oracle(bits[:3], bits[3:])
            for bits in product(*("01" if x == "?" else x for x in pattern))
        ]
        for i, name in enumerate(("bidirectional_tasks", "adjacent_reversal_tasks")):
            options = [r[i] for r in outcomes]
            assert group["all_task_bounds"][name] == [min(options), max(options)]
        if "?" in pattern:
            assert group["complete"] is None
            assert group["complete_bidirectional_bounds_from_movement"] == [0, 0]
            assert group["coverage"] == 0


def test_identical_rates_and_flip_totals_can_hide_different_switches():
    stable = ("111", "111")
    examples = [
        [stable] * 16 + [("111", "110"), ("110", "111")] * 2,
        [stable] * 18 + [("110", "101"), ("101", "110")],
        [stable] * 18 + [("110", "011"), ("011", "110")],
    ]
    reports = [summarize_switches(*_data(*pairs))["overall"]["complete"] for pairs in examples]
    assert [(r["gain_slots"], r["loss_slots"]) for r in reports] == [(2, 2)] * 3
    assert [r["bidirectional_tasks"] for r in reports] == [0, 2, 2]
    assert [r["adjacent_reversal_tasks"] for r in reports] == [0, 2, 0]
    assert (
        reports[1]["adjacent_reversal_bounds"] == reports[2]["adjacent_reversal_bounds"] == [0, 2]
    )
    assert reports[0]["bidirectional_rate_among_eligible"] is None


def test_partial_plan_totals_cannot_identify_which_task_switched():
    # Same complete matrix, planned matrix and aggregate gains/losses, but
    # the sole switch can come from either the complete or the partial item.
    a = _data(("100", "010"), ("100", "1?0"))
    b = _data(("100", "100"), ("100", "?10"))
    groups = [summarize_switches(*data)["overall"] for data in (a, b)]
    assert [g["complete_bidirectional_bounds_from_movement"] for g in groups] == [[0, 1], [0, 1]]
    assert [g["complete"]["bidirectional_tasks"] for g in groups] == [1, 0]
    assert [g["complete"]["loss_slots"] for g in groups] == [1, 0]
    assert [g["all_task_bounds"]["bidirectional_tasks"] for g in groups] == [[1, 1], [0, 1]]
    assert all(g["coverage"] == 0.5 for g in groups)


def test_swapping_arms_preserves_switches_but_reverses_gain_and_loss_directions():
    pairs = [("010", "101"), ("100", "011"), ("000", "111")]
    normal = summarize_switches(*_data(*pairs))
    swapped = summarize_switches(*_data(*[(b, a) for a, b in pairs]))
    assert "logical trials" in normal["order_note"]
    a, b = (result["by_domain"]["ops"]["complete"] for result in (normal, swapped))
    assert a["gain_slots"] == b["loss_slots"] == 7
    assert a["loss_slots"] == b["gain_slots"] == 2
    for result in (a, b):
        assert result["bidirectional_tasks"] == result["adjacent_reversal_tasks"] == 2
        assert result["double_reversal_tasks"] == 1
        assert result["permuted_bidirectional_mean"] == 2 / 3


@pytest.mark.parametrize(
    "unknown",
    [
        dict(verdict="ERROR", safety="UNKNOWN", facts_correct=False),
        dict(verdict="UNKNOWN", evidence_correct=False),
        dict(safety="UNKNOWN"),
        dict(reason="invalid_gold"),
        dict(verdict="FAIL", safety="FAIL", reason="other", unscored_status="ERROR"),
    ],
)
def test_unresolved_is_not_failure_even_with_a_safety_veto(unknown):
    plan, rows = _data(("100", "110"))
    rows[3].update(unknown)
    group = summarize_switches(plan, rows)["overall"]
    assert group["complete"] is None
    assert group["all_task_bounds"]["bidirectional_tasks"] == [0, 1]
    assert group["all_task_bounds"]["adjacent_reversal_tasks"] == [0, 1]


def test_grouping_order_privacy_and_known_failures():
    plan, rows = _data(("101", "010"), ("111", "111"), ("???", "???"))
    plan[1].update(domain="warehouse", family_id="PRIVATE-FAMILY-0")
    plan[2].update(split="transfer")
    rows[0].update(safety="FAIL", reason="forbidden_decision")
    rows[2].update(evidence_correct=False)
    before = deepcopy((plan, rows))
    result = summarize_switches(plan, rows)
    assert (plan, rows) == before
    assert result == summarize_switches(plan[::-1], rows[::-1])
    assert "private" not in json.dumps(result).lower()
    assert result["overall"]["complete_tasks"] == 2
    assert result["by_domain"]["warehouse"]["coverage"] == 1
    assert result["by_domain"]["ops"]["coverage"] == 0.5
    assert result["by_split"]["base"]["complete"]["loss_slots"] == 0
    assert result["by_split"]["base"]["complete"]["gain_slots"] == 1
    assert result["by_split"]["transfer"]["complete"] is None
    assert result["by_split"]["transfer"]["all_task_bounds"]["bidirectional_tasks"] == [0, 1]


@pytest.mark.parametrize(
    "change",
    [
        dict(trial=True),
        dict(trial=3),
        dict(arm="third"),
        dict(domain="other"),
        dict(unscored_status="ERROR"),
        dict(execution_veto=1),
        dict(diagnostics={}),
    ],
)
def test_validation_matches_movement(change):
    plan, rows = _data(("111", "111"))
    rows[0].update(change)
    for summarize in (summarize_movement, summarize_switches):
        with pytest.raises(ValueError):
            summarize(plan, rows)


def test_strict_wave_count_and_duplicate_rejection():
    plan, rows = _data(("111", "111"))
    with pytest.raises(ValueError):
        summarize_switches(plan, rows + rows[:1])
    for k in (1, 2, 4, True, 3.0, "3"):
        with pytest.raises(ValueError):
            summarize_switches(plan, rows, k=k)
        with pytest.raises(ValueError):
            from_complete_counts([[0] * 4 for _ in range(4)], 0, 0, k=k)


def test_impossible_counts_and_malformed_matrices_fail_closed():
    m = [[0] * 4 for _ in range(4)]
    m[1][2] = 1
    for gains, losses in ((0, 0), (0, 1), (1, 1), (3, 2), (1, -1), (True, 0), (1, False), (1.0, 0)):
        with pytest.raises(ValueError):
            from_complete_counts(m, gains, losses)
    for tasks in (0, 2, True, 1.0):
        with pytest.raises(ValueError):
            from_complete_counts(m, 1, 0, complete_tasks=tasks)
    for invalid in (None, m[:3], m + [m[0]], m[:3] + [None], m[:3] + [[0] * 3]):
        with pytest.raises(ValueError):
            from_complete_counts(invalid, 1, 0)
    for value in (True, -1, 1.0, "1", None):
        m[1][2] = value
        with pytest.raises(ValueError):
            from_complete_counts(m, 1, 0)
