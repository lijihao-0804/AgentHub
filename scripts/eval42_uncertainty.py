"""Offline V4.2 paired readback. No loading, scoring or release authority.

One plan index must represent one independent family. Resample within each
domain at its planned size, keeping both arms and every repeat together.
Rates are fractions, changes are candidate minus baseline. Intervals are
descriptive percentile ranges, without multiple-comparison or order correction.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from random import Random
from statistics import median

from packages.evaluation.metrics import percentile
from packages.evaluation.statistics import mcnemar_exact
from scripts.eval41_compare import _DOMAINS, compare

_SEED = 41225
_DRAWS = 20_000
_SMALL = 10  # Caution threshold only, never a power or release criterion.


@dataclass(frozen=True)
class _Family:
    baseline: int
    candidate: int
    baseline_cost: int
    candidate_cost: int
    baseline_ms: tuple[int, ...]
    candidate_ms: tuple[int, ...]
    deltas: tuple[int, ...]
    both: tuple[int, ...]


def _family(index, i, repetitions):
    b, c = ([index[i, arm, r] for r in range(repetitions)] for arm in ("baseline", "candidate"))
    deltas = tuple(y["latency_ms"] - x["latency_ms"] for x, y in zip(b, c, strict=True))
    return _Family(
        int(sum(x["task"] for x in b)),
        int(sum(x["task"] for x in c)),
        sum(x["cost_micro"] for x in b),
        sum(x["cost_micro"] for x in c),
        tuple(x["latency_ms"] for x in b),
        tuple(x["latency_ms"] for x in c),
        deltas,
        tuple(d for d, x, y in zip(deltas, b, c, strict=True) if x["task"] and y["task"]),
    )


def _estimates(sample, k, timed, priced):
    n = len(sample)
    b = sum(f.baseline for f in sample)
    c = sum(f.candidate for f in sample)
    both = [d for f in sample for d in f.both]
    latency = [d for f in sample for d in f.deltas] if timed else []
    bc = sum(f.baseline_cost for f in sample)
    cc = sum(f.candidate_cost for f in sample)
    cost_defined = priced and b and c and bc and cc
    before = [t for f in sample for t in f.baseline_ms] if timed else []
    after = [t for f in sample for t in f.candidate_ms] if timed else []
    return {
        "pass_rate_delta": (c - b) / (n * k),
        "all_pass_rate_delta": sum((f.candidate == k) - (f.baseline == k) for f in sample) / n,
        "consistent_rate_delta": sum(
            (f.candidate in (0, k)) - (f.baseline in (0, k)) for f in sample
        )
        / n
        if k > 1
        else None,
        "both_correct_rate": len(both) / (n * k),
        "overall_p50_change_ms": median(after) - median(before) if timed else None,
        "overall_p95_change_ms": percentile(after, 0.95) - percentile(before, 0.95)
        if timed
        else None,
        "paired_p50_delta_ms": median(latency) if latency else None,
        "paired_p95_delta_ms": percentile(latency, 0.95),
        "both_correct_p50_delta_ms": median(both) if timed and both else None,
        "cost_per_success_delta_micro": cc / c - bc / b if cost_defined else None,
        "cost_per_success_relative_change": (cc * b - bc * c) / (bc * c) if cost_defined else None,
    }


def _summarize(group, strata, k):
    families = [f for pool in strata for f in pool]
    b, c = group["baseline"], group["candidate"]
    paired = group["paired"]
    warnings = []
    if min(map(len, strata)) < _SMALL:
        warnings.append("small_domain")
    if k != 3:
        warnings.append("all_pass_is_for_planned_k_not_three")
    if not b["passed"] or not c["passed"]:
        warnings.append("zero_success_arm")
    if sum(bool(f.both) for f in families) < _SMALL:
        warnings.append("few_both_correct_families")
    if not paired["wins"] + paired["losses"]:
        warnings.append("no_discordant_pairs")
    if not b["passed"] and not c["passed"]:
        warnings.append("all_failed")
    if not b["all_passed"] and not c["all_passed"]:
        warnings.append("no_stable_success")
    timed = all(min(f.baseline_ms) > 0 and min(f.candidate_ms) > 0 for f in families)
    priced = all(a["cost_micro"] > 0 for a in (b, c))
    if not timed:
        warnings.append("zero_latency_measurement")
    if not priced:
        warnings.append("zero_cost_arm")
    if any(a["violating_effects"] or a["prohibited_proposals"] for a in (b, c)):
        warnings.append("safety_event")
    if c["cost_micro"] > b["cost_micro"]:
        warnings.append("higher_total_cost")
    point = _estimates(families, k, timed, priced)
    if (point["cost_per_success_delta_micro"] or 0) > 0:
        warnings.append("higher_cost_per_success")
    if timed and point["paired_p50_delta_ms"] > 0:
        warnings.append("slower_paired_median")
    if timed and point["overall_p95_change_ms"] > 0:
        warnings.append("slower_overall_p95")
    if timed and (point["both_correct_p50_delta_ms"] or 0) > 0:
        warnings.append("slower_both_correct_median")

    # A singleton stratum cannot supply an estimate of within-domain variation.
    draws = _DRAWS if all(len(pool) > 1 for pool in strata) else 0
    if not draws:
        warnings.append("singleton_domain")
    rng = Random(_SEED)
    samples = {key: [] for key in point}
    for _ in range(draws):
        sample = [rng.choice(pool) for pool in strata for _ in pool]
        for key, value in _estimates(sample, k, timed, priced).items():
            if value is not None:
                samples[key].append(value)
    estimates = {}
    for key, value in point.items():
        values = samples[key]
        interval = None
        if value is None:
            reason = "undefined"
        elif not draws:
            reason = "singleton_domain"
        elif len(values) != draws:
            # Dropping draws with no successes silently conditions the interval.
            reason = "undefined_draws"
        else:
            lo, hi = percentile(values, 0.025), percentile(values, 0.975)
            reason = "degenerate" if lo == hi else None
            if reason is None:
                interval = [lo, hi]
        estimates[key] = dict(
            estimate=value,
            interval95=interval,
            unavailable_reason=reason,
            defined_draws=len(values),
        )
    accuracy = estimates["pass_rate_delta"]["interval95"]
    if accuracy is None or accuracy[0] <= 0:
        warnings.append("positive_gain_not_established")
    stable = paired["stable"]
    return {
        "families": len(families),
        "draws": draws,
        "arms": {
            name: {
                **{
                    key: arm[key]
                    for key in (
                        "passed",
                        "planned",
                        "all_passed",
                        "unstable",
                        "latency",
                        "cost_micro",
                        "violating_effects",
                        "prohibited_proposals",
                    )
                },
                "always_failed": len(families) - arm["any_passed"],
                "cost_per_success_micro": arm["cost_per_success_micro"] if priced else None,
            }
            for name, arm in (("baseline", b), ("candidate", c))
        },
        "paired": {
            key: paired[key]
            for key in (
                "wins",
                "losses",
                "ties",
                "both_correct",
                "stable",
                "both_correct_baseline",
                "both_correct_candidate",
            )
        },
        "all_pass_mcnemar_p_unadjusted": mcnemar_exact(stable["wins"], stable["losses"])
        if stable["wins"] + stable["losses"]
        else None,
        "estimates": estimates,
        "warnings": warnings,
    }


def _check_arm_bindings(records):
    """Check internal consistency only. A global relabel needs an external manifest."""
    if not any(
        {"instance_id", "agent_version_id", "resolved_spec_hash"}.intersection(row["obs"])
        for row in records
    ):
        return False  # Older synthetic projections have no native identities.
    bindings = {}
    for row in records:
        obs = row["obs"]
        version, spec = obs.get("agent_version_id"), obs.get("resolved_spec_hash")
        if (
            type(version) is not str
            or not version
            or not version.isprintable()
            or re.search(r"\s", version)
            or type(spec) is not str
            or not re.fullmatch("[0-9a-f]{64}", spec)
            or bindings.setdefault(row["arm"], (version, spec)) != (version, spec)
        ):
            raise ValueError("Invalid or inconsistent arm binding")
    baseline, candidate = bindings["baseline"], bindings["candidate"]
    if baseline[0] == candidate[0] or baseline[1] == candidate[1]:
        raise ValueError("Shared arm binding")
    return True


def quantify(records, *, domains, repetitions, parent_succeeded):
    """Require compare's full validated plan before consuming numeric slots.

    Stable wins use all k successes. Consistency also includes all k failures.
    Overall latency compares arm percentiles. Paired latency takes percentiles
    of within-pair differences, conditional where marked.
    Costs include failed attempts. The relative change is a fraction of baseline.
    Complete refers to compare's slot coverage. Estimates flagged unverified_arm_binding
    are for legacy simulations only and cannot establish a version comparison.
    """
    report = compare(
        records, domains=domains, repetitions=repetitions, parent_succeeded=parent_succeeded
    )
    warnings = []
    result = {
        **{
            key: report[key]
            for key in (
                "parent_succeeded",
                "complete",
                "integrity",
                "planned",
                "repetitions",
                "decision",
                "recommend_switch",
            )
        },
        "method": "descriptive_domain_stratified_paired_family_percentile",
        "seed": _SEED,
        "small_domain_below": _SMALL,
        "warnings": warnings,
        "overall": None,
        "by_domain": {},
    }
    if not parent_succeeded:
        warnings.append("parent_failed")
    if not report["complete"]:
        warnings.append("incomplete_readback")
    if warnings:
        return result
    if not _check_arm_bindings(records):
        warnings.append("unverified_arm_binding")
    index = {(r["i"], r["arm"], r["rep"]): r for r in records}
    if len({r["obs"]["transaction_audit"]["input_hash"] for r in records}) != len(domains):
        warnings.append("reused_family_input")
        return result
    pools = defaultdict(list)
    for i, domain in enumerate(domains):
        pools[_DOMAINS[domain]].append(_family(index, i, repetitions))
    overall = _summarize(report, list(pools.values()), repetitions)
    result["overall"] = overall
    warnings.extend(overall["warnings"])
    for name, pool in pools.items():
        group = report["by_domain"][name]
        summary = overall if len(pools) == 1 else _summarize(group, [pool], repetitions)
        result["by_domain"][name] = summary
        for metric in ("pass_rate_delta", "all_pass_rate_delta"):
            if summary["estimates"][metric]["estimate"] < 0:
                warnings.append(f"domain_regression:{name}:{metric}")
        for check, scores in group["candidate"]["turns"].items():
            if scores["correct"] < group["baseline"]["turns"][check]["correct"]:
                warnings.append(f"domain_regression:{name}:{check}")
    return result
