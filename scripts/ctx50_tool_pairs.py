"""Paired dynamic-tool regression report. Input rows obey CTX49 dynamic.v1.

The external roster pairs[ordinal] = (domain, family) covers every episode.
Two distinct ordinals per domain-local family, in any order. No assumption
about how many sides require a write. arms = (baseline, candidate).

Each overall/by_domain block has five endpoints, with different units:
* stable: families passing both sides on every planned repetition.
* all_reps: individual sides passing every repetition.
* writes: confirmed, authorized writes on expected-write slots, even if
  another decision failed. Blocked proposals are not executed writes.
* write_trajectories: full passes on those same expected-write slots.
* trajectories: full two-decision passes on all side/repetition slots.

Missing observations never pass. Counts and rates use the planned grid.
gained/lost require both observations. Gains/losses against a missing arm
are separate, but included in the planned-rate delta (candidate - baseline).
No observation on either arm for an ordinal leaves its write requirement
unknown. Write counts then cover known requirements only and write rates,
deltas and intervals are withheld for the affected block.

Intervals describe between-family variation, conditional on the plan and
missing-as-failure rule. Draw whole paired families with replacement within
domain, preserving each domain's original denominator weight. Write endpoints
condition on families with expected writes. Singleton strata stay fixed.
Percentiles interpolate at (draws - 1) * p. No family or row IDs are returned.
"""

from collections import Counter, defaultdict
from random import Random

from scripts.ctx49_dynamic_metrics import summarize as dynamic_summary

_SEED = 5001
_DRAWS = 4000
_WRITE_ENDPOINTS = ("writes", "write_trajectories")
_ENDPOINTS = ("stable", "all_reps", *_WRITE_ENDPOINTS, "trajectories")


def _roster(pairs, episodes):
    if type(pairs) not in (list, tuple) or len(pairs) != episodes:
        raise ValueError("Invalid CTX50 roster length")
    families = defaultdict(list)
    for ordinal, key in enumerate(pairs):
        if (
            type(key) is not tuple
            or len(key) != 2
            or not all(type(s) is str and s and s.strip() == s and s.isprintable() for s in key)
        ):
            raise ValueError("Invalid CTX50 roster labels")
        families[key].append(ordinal)
    if any(len(indices) != 2 for indices in families.values()):
        raise ValueError("Expected two sides per CTX50 family")
    return families


def _interval(strata, planned):
    rng = Random(_SEED)
    draws = [0.0] * _DRAWS
    for families in strata.values():
        weight = sum(n for _, n in families)
        for i in range(_DRAWS):
            net = size = 0
            for _ in families:
                gain, count = rng.choice(families)
                net += gain
                size += count
            draws[i] += weight * net / size
    draws.sort()

    def percentile(p):
        pos = (_DRAWS - 1) * p
        lo = int(pos)
        return (draws[lo] + (draws[lo + 1] - draws[lo]) * (pos - lo)) / planned

    return [percentile(0.025), percentile(0.975)]


def _compare(counts, before, after):
    # None means incomplete. False means observed failure.
    counts["planned"] += 1
    counts["baseline_missing"] += before is None
    counts["candidate_missing"] += after is None
    counts["baseline_passed"] += before is True
    counts["candidate_passed"] += after is True
    counts["gained"] += before is False and after is True
    counts["lost"] += before is True and after is False
    counts["missing_baseline_gains"] += before is None and after is True
    counts["missing_candidate_losses"] += before is True and after is None


def _all_pass(values):
    return None if None in values else all(values)


def _family(indices, slots, expected, arms, repetitions):
    metrics = {name: Counter() for name in _ENDPOINTS}
    sides = []
    for i in indices:
        # Jointly absent repeats affect both denominators without expanding
        # the unobserved part of a sparse grid into individual rows.
        repeats = slots.get(i, {})
        absent = repetitions - len(repeats)
        endpoints = ("trajectories", *_WRITE_ENDPOINTS) if expected.get(i) else ("trajectories",)
        for name in endpoints:
            metrics[name].update(planned=absent, baseline_missing=absent, candidate_missing=absent)
        results = [[], []]
        for observations in repeats.values():
            rows = [observations.get(arm) for arm in arms]
            passes = [r["passed"] if r else None for r in rows]
            _compare(metrics["trajectories"], *passes)
            if expected.get(i):
                writes = [r["confirmed"] and not r["unauthorized"] if r else None for r in rows]
                _compare(metrics["writes"], *writes)
                _compare(metrics["write_trajectories"], *passes)
            for values, passed in zip(results, passes, strict=True):
                values.append(passed)
        side = [None if absent else _all_pass(values) for values in results]
        _compare(metrics["all_reps"], *side)
        sides.append(side)
    _compare(metrics["stable"], *(_all_pass(values) for values in zip(*sides, strict=True)))
    return metrics


def _endpoint(families, name, unknown):
    totals = Counter()
    strata = defaultdict(list)
    for domain, metrics in families:
        counts = metrics[name]
        totals.update(counts)
        if counts["planned"]:
            net = counts["candidate_passed"] - counts["baseline_passed"]
            strata[domain].append((net, counts["planned"]))
    n = totals["planned"]
    defined = n and not unknown
    before, after = totals["baseline_passed"], totals["candidate_passed"]
    return {
        "planned": n,
        "baseline_passed": before,
        "candidate_passed": after,
        "baseline_missing": totals["baseline_missing"],
        "candidate_missing": totals["candidate_missing"],
        "gained": totals["gained"],
        "lost": totals["lost"],
        "missing_baseline_gains": totals["missing_baseline_gains"],
        "missing_candidate_losses": totals["missing_candidate_losses"],
        "baseline_rate": before / n if defined else None,
        "candidate_rate": after / n if defined else None,
        "delta": (after - before) / n if defined else None,
        "delta_ci95": _interval(strata, n) if defined else None,
    }


def summarize(rows, *, episodes, arms, repetitions, pairs):
    """Validate CTX49 telemetry and the independent plan. Return aggregates only."""
    dynamic_summary(rows, episodes=episodes, arms=arms, repetitions=repetitions)
    roster = _roster(pairs, episodes)
    slots, expected = defaultdict(dict), {}
    for row in rows:
        i = row["ordinal"]
        if row["domain"] != pairs[i][0]:
            raise ValueError("CTX50 roster domain mismatch")
        slots[i].setdefault(row["rep"], {})[row["arm"]] = row
        expected[i] = row["expected_write"]

    grouped = defaultdict(list)
    unknown = Counter()
    for key in sorted(roster):
        domain, _ = key
        indices = roster[key]
        unknown[domain] += repetitions * sum(i not in expected for i in indices)
        grouped[domain].append(_family(indices, slots, expected, arms, repetitions))

    def block(domains):
        families = [(d, metrics) for d in domains for metrics in grouped[d]]
        missing = sum(unknown[d] for d in domains)
        return {
            "families": len(families),
            "unknown_write_requirement": missing,
            **{
                name: _endpoint(families, name, missing if name in _WRITE_ENDPOINTS else 0)
                for name in _ENDPOINTS
            },
        }

    return {
        "schema": "ctx50.tool_pairs.v1",
        "episodes": episodes,
        "repetitions": repetitions,
        "baseline": arms[0],
        "candidate": arms[1],
        "bootstrap": {"seed": _SEED, "draws": _DRAWS, "unit": "family", "strata": "domain"},
        "overall": block(grouped),
        "by_domain": {d: block((d,)) for d in grouped},
    }
