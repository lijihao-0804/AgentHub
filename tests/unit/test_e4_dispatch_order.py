from collections import Counter
from copy import deepcopy

import pytest

from packages.evaluation.dispatch_order import audit_dispatches
from packages.evaluation.paired_order import order_slots


def _send(plan, slot, rank, at, count=None):
    item, arm, trial = plan[slot]
    count = trial if count is None else count
    return dict(
        event="send",
        rank=rank,
        arm=("baseline", "candidate")[arm],
        item=item,
        trial=trial,
        occurrence=count,
        planned=plan.index((item, arm, count)),
        elapsed_ms=at,
    )


def _return(rank, duration, complete=True):
    return dict(event="return", rank=rank, elapsed_ms=duration, complete=complete)


def _serial(size, order=None):
    plan = order_slots(size)
    counts = Counter()
    for rank, slot in enumerate(range(len(plan)) if order is None else order):
        pair = plan[slot][:2]
        yield _send(plan, slot, rank, 100 + rank * 10, counts[pair])
        counts[pair] += 1
        yield _return(rank, 4)


def test_full_plan_with_partial_block_is_anonymous_and_does_not_mutate_events():
    events = list(_serial(9))
    events[0]["extra"] = "omit-this"
    before = deepcopy(events)
    result = audit_dispatches(9, iter(events))
    assert events == before
    assert "omit-this" not in str(result)
    waves = result.pop("waves")
    assert all(type(value) is int for value in result.values())
    assert result["complete"] == result["timing_complete"] == 1
    assert result["sends"] == result["complete_returns"] == result["planned_slots"] == 54
    assert result["inversions"] == result["displaced_sends"] == result["lead_flips"] == 0
    assert (result["baseline_first"], result["candidate_first"]) == (14, 13)
    assert result["peak_in_flight"] == 1
    assert waves == [
        dict(sends=18, timed_intervals=18, finish_ms=end, span_ms=174) for end in (274, 454, 634)
    ]


def test_actual_trial_swaps_are_visible_even_if_occurrence_plan_looks_perfect():
    events = list(_serial(1, [3, 1, 2, 0, 4, 5]))
    assert [e["planned"] for e in events[::2]] == list(range(6))
    result = audit_dispatches(1, events)
    assert result["complete"] == 1
    assert result["missing_sends"] == result["duplicate_slots"] == 0
    assert result["planned_mismatches"] == result["occurrence_trial_mismatches"] == 2
    assert result["first_planned_rank"] == result["first_sent_slot"] == 3
    assert result["inversions"] == 5
    assert result["max_abs_displacement"] == 3
    assert result["sum_abs_displacement"] == 6
    assert result["displaced_sends"] == result["lead_flips"] == 2
    assert [w["finish_ms"] for w in result["waves"]] == [134, 124, 154]


def test_reverse_returns_overlap_across_waves_and_touching_endpoints_do_not():
    plan = order_slots(2)
    result = audit_dispatches(
        2,
        [
            _send(plan, 0, 0, 100),
            _send(plan, 1, 1, 101),
            _send(plan, 4, 2, 102),
            _return(2, 1),
            _return(1, 5),
            _send(plan, 3, 3, 110),
            _return(0, 10),
            _return(3, 2),
        ],
    )
    assert result["time_reversals"] == result["rank_reversals"] == 0
    assert result["timed_intervals"] == 4
    assert result["peak_in_flight"] == 3
    assert result["cross_wave_overlap_pairs"] == 2
    assert result["same_item_overlap_pairs"] == result["same_item_cross_wave_pairs"] == 1
    assert result["missing_sends"] == 8
    assert result["waves"][0]["finish_ms"] == -1


def test_errors_and_incomplete_responses_close_intervals_but_are_not_success():
    events = list(_serial(1))
    events[1] = dict(event="error", rank=0, elapsed_ms=10)
    events[3]["complete"] = False
    result = audit_dispatches(1, events)
    assert result["errors"] == result["incomplete_returns"] == 1
    assert result["complete_returns"] == 4
    assert result["missing_terminals"] == result["complete"] == 0
    assert result["timing_complete"] == 1
    assert result["waves"][0]["span_ms"] == 14
    result = audit_dispatches(1, events[:-1])
    assert result["timing_complete"] == 0
    assert result["missing_terminals"] == 1
    assert result["waves"][2]["span_ms"] == -1


def test_duplicates_gaps_and_orphans_do_not_repair_each_other():
    plan = order_slots(1)
    result = audit_dispatches(
        1,
        [
            _return(2, 0),
            _send(plan, 0, 0, 0),
            _return(0, 2),
            _return(0, 2),
            _send(plan, 0, 2, 2),
            _send(plan, 1, 2, 3),
            _send(plan, 2, 1, 4),
        ],
    )
    assert result["duplicate_ranks"] == result["duplicate_slots"] == 1
    assert result["duplicate_terminals"] == result["orphan_terminals"] == 1
    assert result["sends"] == result["missing_ranks"] == 3
    assert result["missing_sends"] == 4
    assert result["rank_reversals"] == 1
    assert result["missing_terminals"] == 2
    assert result["timed_intervals"] == result["complete"] == 0
    assert result["first_planned_rank"] == -1


@pytest.mark.parametrize("value", [None, False, -1, float("nan"), float("inf"), "1"])
def test_invalid_times_leave_dispatch_geometry_intact(value):
    events = list(_serial(1))
    events[0]["elapsed_ms"] = events[-1]["elapsed_ms"] = value
    result = audit_dispatches(1, events)
    assert result["invalid_times"] == 2
    assert result["sends"] == result["complete_returns"] == 6
    assert result["timed_intervals"] == 4
    assert result["timing_complete"] == result["complete"] == 0
    assert [w["finish_ms"] for w in result["waves"]] == [-1, 134, -1]


def test_absolute_time_reversal_and_rounding_tolerance():
    events = list(_serial(1))
    events[1]["elapsed_ms"] = 10.001
    result = audit_dispatches(1, events)
    assert result["time_reversals"] == result["same_item_overlap_pairs"] == 0
    assert result["peak_in_flight"] == 1
    events[1]["elapsed_ms"] = 11
    result = audit_dispatches(1, events)
    assert result["time_reversals"] == 1
    assert result["timing_complete"] == 0
    assert result["waves"][0]["finish_ms"] == -1


def test_same_wave_overlap_and_zero_length_interval_with_tied_sends():
    plan = order_slots(1)
    result = audit_dispatches(
        1,
        [
            _send(plan, 1, 0, 10),
            _send(plan, 0, 1, 10),
            _send(plan, 2, 2, 10),
            _return(2, 0),
            _return(0, 1),
            _return(1, 1),
        ],
    )
    assert result["peak_in_flight"] == 2
    assert result["same_item_overlap_pairs"] == result["candidate_first"] == 1
    assert result["cross_wave_overlap_pairs"] == result["same_item_cross_wave_pairs"] == 0
    assert result["waves"][0]["span_ms"] == 1


def test_planned_is_only_a_cross_check_and_missing_rank_is_distinct_from_missing_slot():
    events = list(_serial(1))
    events[0]["planned"] = events[2]["planned"]
    result = audit_dispatches(1, events)
    assert result["complete"] == result["planned_mismatches"] == 1
    assert result["occurrence_trial_mismatches"] == result["duplicate_slots"] == 0
    events[-2]["rank"] = events[-1]["rank"] = 6
    result = audit_dispatches(1, events)
    assert result["missing_ranks"] == 1
    assert result["missing_sends"] == result["complete"] == 0


def test_broken_events_never_supply_a_trial_or_a_success_by_inference():
    send = next(_serial(1))
    del send["trial"]
    result = audit_dispatches(
        1,
        [
            send,
            dict(send, trial=True),
            dict(send, trial=3),
            dict(send, trial=0, arm="other"),
            dict(send, trial=0, item=-1),
            dict(send, trial=0, rank=False),
            {"dry": True},
            None,
            _return(0, 1, complete=1),
            _return(0, 2),
        ],
    )
    assert result["invalid_events"] == 9
    assert result["orphan_terminals"] == 1
    assert result["missing_sends"] == 6
    assert result["sends"] == result["complete_returns"] == 0
    assert result["first_sent_slot"] == -1
    assert result.keys() == audit_dispatches(1, []).keys()
