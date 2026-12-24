"""Anonymous diagnostics at the Python send point, not provider arrival times."""

from collections import Counter
from collections.abc import Iterable, Mapping
from itertools import combinations

from packages.evaluation.paired_order import REPETITIONS, order_slots

_ARMS = ("baseline", "candidate")


def _time_us(value: object) -> int | None:
    # The logger rounds each clock reading to 0.001 ms. Reject bool, NaN,
    # infinity and values beyond exact integer microsecond resolution.
    if type(value) in (int, float) and 0 <= value < 2**53 / 1000:
        return round(value * 1000)
    return None


def audit_dispatches(size: int, events: Iterable[Mapping]) -> dict:
    """Audit one append-ordered run. All positions and trials are zero-based.

    The true slot comes from item, arm and trial. Occurrence and planned are
    diagnostics only. Order statistics use distinct send ranks, even on failures.
    A lead is the first arm sent for a unique item/trial pair. Timing uses
    unambiguous [send, send + duration) intervals, including errors. Overlaps
    count pairs in flight by both log order and time. Wave finish is relative
    to run start, span to first send in that wave. Missing positions and
    unknown times use -1. Only trust full timing when timing_complete is 1.
    A complete run can have inversions, overlaps and planned-slot mismatches.
    """
    plan = order_slots(size)
    slots = {slot: index for index, slot in enumerate(plan)}
    sends, ends = {}, {}
    duplicate_sends, duplicate_ends = set(), set()
    counts = {
        "complete_returns": 0,
        "incomplete_returns": 0,
        "errors": 0,
        "orphan_terminals": 0,
        "duplicate_ranks": 0,
        "duplicate_terminals": 0,
        "invalid_events": 0,
        "invalid_times": 0,
        "rank_reversals": 0,
        "time_reversals": 0,
        "planned_mismatches": 0,
        "occurrence_trial_mismatches": 0,
        "baseline_first": 0,
        "candidate_first": 0,
        "lead_flips": 0,
        "cross_wave_overlap_pairs": 0,
        "same_item_overlap_pairs": 0,
        "same_item_cross_wave_pairs": 0,
        "peak_in_flight": 0,
    }
    last_rank = last_start = latest = -1
    for event in events:
        if not isinstance(event, Mapping):
            counts["invalid_events"] += 1
            continue
        kind, rank = event.get("event"), event.get("rank")
        if (
            type(rank) is not int
            or rank < 0
            or kind not in ("send", "return", "error")
            or (kind == "return" and type(event.get("complete")) is not bool)
            or (kind != "return" and "complete" in event)
        ):
            counts["invalid_events"] += 1
            continue
        elapsed = _time_us(event.get("elapsed_ms"))
        counts["invalid_times"] += elapsed is None
        if kind == "send":
            item, arm, trial = event.get("item"), event.get("arm"), event.get("trial")
            if (
                type(item) is not int
                or not 0 <= item < size
                or arm not in _ARMS
                or type(trial) is not int
                or not 0 <= trial < REPETITIONS
            ):
                counts["invalid_events"] += 1
                continue
            if rank in sends:
                counts["duplicate_ranks"] += 1
                duplicate_sends.add(rank)
                continue
            slot = slots[item, _ARMS.index(arm), trial]
            sends[rank] = slot, elapsed
            planned, occurrence = event.get("planned"), event.get("occurrence")
            counts["planned_mismatches"] += type(planned) is not int or planned != slot
            counts["occurrence_trial_mismatches"] += (
                type(occurrence) is not int or occurrence != trial
            )
            if (
                type(planned) is not int
                or not 0 <= planned < len(plan)
                or type(occurrence) is not int
                or not 0 <= occurrence < REPETITIONS
            ):
                counts["invalid_events"] += 1
            counts["rank_reversals"] += rank < last_rank
            last_rank = rank
            when = elapsed
        else:
            if rank not in sends:
                counts["orphan_terminals"] += 1
                continue
            if rank in ends:
                counts["duplicate_terminals"] += 1
                duplicate_ends.add(rank)
                continue
            if kind == "error":
                counts["errors"] += 1
            else:
                counts["complete_returns" if event["complete"] else "incomplete_returns"] += 1
            start = sends[rank][1]
            when = None if start is None or elapsed is None else start + elapsed
            # After this many sends, the log has already closed this request.
            # Two rounded readings can otherwise invent a 1-us overlap.
            ends[rank] = when, len(sends)
        if when is not None:
            # A terminal time adds two rounded readings. Return ranks need not
            # be monotone, but absolute log times must agree to rounding error.
            if when + 2 < latest or (kind == "send" and when < last_start):
                counts["time_reversals"] += 1
            latest = max(latest, when)
            if kind == "send":
                last_start = when

    hits = Counter(slot for slot, _ in sends.values())
    _audit_positions(plan, slots, sends, hits, duplicate_sends, counts)
    waves = _audit_timing(plan, sends, ends, hits, duplicate_sends | duplicate_ends, counts)
    counts["timing_complete"] = int(
        counts["timed_intervals"] == len(plan)
        and not any(
            counts[k]
            for k in (
                "missing_sends",
                "missing_ranks",
                "duplicate_slots",
                "invalid_events",
                "invalid_times",
                "rank_reversals",
                "time_reversals",
                "orphan_terminals",
            )
        )
    )
    counts["complete"] = int(counts["timing_complete"] and counts["complete_returns"] == len(plan))
    return {**counts, "waves": waves}


def _audit_positions(plan, slots, sends, hits, duplicate_sends, counts):
    ranks = sorted(sends)
    actual = [sends[r][0] for r in ranks]
    distances = [abs(r - sends[r][0]) for r in ranks]
    counts["missing_sends"] = len(plan) - len(hits)
    counts["duplicate_slots"] = len(sends) - len(hits)
    counts["missing_ranks"] = len(plan) - sum(r < len(plan) for r in ranks)
    counts["sends"] = len(sends)
    counts["planned_slots"] = len(plan)
    counts["inversions"] = sum(a > b for a, b in combinations(actual, 2))
    counts["displaced_sends"] = sum(d != 0 for d in distances)
    counts["max_abs_displacement"] = max(distances, default=-1)
    counts["sum_abs_displacement"] = sum(distances)
    by_slot = {sends[r][0]: r for r in ranks if r not in duplicate_sends and hits[sends[r][0]] == 1}
    counts["first_planned_rank"] = by_slot.get(0, -1)
    counts["first_sent_slot"] = sends[0][0] if 0 in sends and 0 not in duplicate_sends else -1
    for a, (item, arm, trial) in enumerate(plan):
        if arm == 0 and a in by_slot:
            b = slots[item, 1, trial]
            if b in by_slot:
                before = by_slot[a] < by_slot[b]
                counts["baseline_first" if before else "candidate_first"] += 1
                counts["lead_flips"] += before != (a < b)


def _audit_timing(plan, sends, ends, hits, ambiguous, counts):
    counts["missing_terminals"] = len(sends) - len(ends)
    intervals = [[] for _ in range(REPETITIONS)]
    active = []
    for index, (rank, (slot, start)) in enumerate(sends.items()):
        if rank in ambiguous or rank not in ends:
            continue
        end, stop = ends[rank]
        if end is None:
            continue
        item, _, wave = plan[slot]
        intervals[wave].append((start, end))
        if start == end:
            continue
        active = [x for x in active if x[0] > start and x[1] > index]
        for _, _, other_item, other_wave in active:
            counts["cross_wave_overlap_pairs"] += other_wave != wave
            counts["same_item_overlap_pairs"] += other_item == item
            counts["same_item_cross_wave_pairs"] += other_item == item and other_wave != wave
        active.append((end, stop, item, wave))
        counts["peak_in_flight"] = max(counts["peak_in_flight"], len(active))

    counts["timed_intervals"] = sum(map(len, intervals))
    waves = []
    for wave, times in enumerate(intervals):
        visits = [hits[pos] for pos, (_, _, w) in enumerate(plan) if w == wave]
        full = (
            not counts["time_reversals"]
            and len(times) == len(visits)
            and all(n == 1 for n in visits)
        )
        finish = max(e for _, e in times) if full else None
        waves.append(
            {
                "sends": sum(visits),
                "timed_intervals": len(times),
                "finish_ms": finish / 1000 if full else -1,
                "span_ms": (finish - min(s for s, _ in times)) / 1000 if full else -1,
            }
        )

    return waves
