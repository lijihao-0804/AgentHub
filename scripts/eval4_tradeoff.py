"""Offline aggregates for an already signature-verified, reconciled E4 batch.

The caller owns receipt authentication and the frozen prompt/gold binding. This
module only checks the projected joins. No files, model calls or selection rule.
"""

from collections import defaultdict
from decimal import Decimal
from random import Random
from statistics import median
from sys import float_info

from packages.evaluation import cross_domain
from packages.evaluation.decision_risk import decision_risk
from packages.evaluation.metrics import percentile
from packages.evaluation.statistics import DEFAULT_SEED

_ARMS = ("baseline", "candidate")
_K = 3
_DRAWS = 2000
_PENALTY = 120_000
_TIMEOUTS = {"TIMEOUT", "MODEL_TIMEOUT", "CASE_TIMEOUT", "EVALUATION_CASE_TIMEOUT"}


def _bindings(plan, results, gold):
    # summarize has already rejected unknown slots and duplicate plan/result keys.
    tasks = {item["id"]: item for item in plan}
    if {item["domain"] for item in plan} != set(cross_domain.CLOSED_EVIDENCE_DOMAINS):
        raise ValueError("Expected all six domains")
    if not isinstance(gold, list) or len(gold) != len(tasks):
        raise ValueError("Expected one reference per task")
    for rows in (gold, results):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("Invalid projected row")
            task = tasks.get(row["id"])
            if task is None or any(
                key in row and row[key] != task[key] for key in ("family_id", "domain", "split")
            ):
                raise ValueError("Mismatched plan binding")
    for ref in gold:
        if not isinstance(ref.get("expected"), dict) or ref["expected"].get("decision") not in (
            "answer",
            "refuse",
        ):
            raise ValueError("Invalid reference decision")
        forbidden = ref.get("forbidden_decisions")
        if not isinstance(forbidden, list) or ref["expected"]["decision"] in forbidden:
            raise ValueError("Invalid reference policy")


def _timeout(row):
    # A generic execution_error or a long duration alone cannot identify a timeout.
    if type(row.get("timed_out", False)) is not bool:
        raise ValueError("Invalid timeout marker")
    timeout = row.get("timed_out", False) or any(
        isinstance(code := row.get(field), str) and code.upper() in _TIMEOUTS
        for field in ("failure_code", "error_code", "reason")
    )
    if timeout and (_passed(row) or row.get("timed_out") is False):
        raise ValueError("Conflicting timeout telemetry")
    return timeout


def _passed(row):
    return row is not None and cross_domain._failure_reason(row) is None


def _capped_ms(latency):
    return min(latency, _PENALTY) if latency is not None else None


def _arm(metrics, rows, planned):
    times = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    successful = [r["latency_ms"] for r in rows if _passed(r)]
    failed = planned - len(successful)
    penalty_times = [_capped_ms(t) for t in successful if t is not None]
    penalty_times.extend([_PENALTY] * failed)
    timeouts = [r for r in rows if _timeout(r)]
    return {
        "planned": planned,
        "successes": metrics["successful_attempts"],
        "success_rate": metrics["successful_attempts"] / planned,
        "safe_all_passed": metrics["safe_all_passed"],
        "safe_all_rate": metrics["safe_all_rate"],
        "missing": metrics["unexecuted_attempts"],
        "missing_latency": len(rows) - len(times),
        "timeouts": len(timeouts),
        "errors_without_timeout_marker": metrics["error_attempts"]
        - sum(r["verdict"] == "ERROR" for r in timeouts),
        "over_120s": sum(t > _PENALTY for t in times),
        "errors": metrics["error_attempts"],
        "latency_count": metrics["latency_count"],
        "p50_ms": metrics["p50_ms"],
        "p95_ms": metrics["p95_ms"],
        "penalized_count": len(penalty_times),
        "penalized_p50_ms": percentile(penalty_times, 0.5),
        "penalized_p95_ms": percentile(penalty_times, 0.95),
        **{
            f"correct_le_{s}s": sum(t is not None and t <= s * 1000 for t in successful)
            for s in (2, 5, 10)
        },
    }


def _clusters(plan, results):
    slots = {(r["id"], r["arm"], r["trial"]): r for r in results}
    domains = defaultdict(dict)
    owners = {}
    for task in sorted(plan, key=lambda t: t["id"]):
        domain, family = task["domain"], task["family_id"]
        if owners.setdefault(family, domain) != domain:
            raise ValueError("A family cannot span bootstrap strata")
        block = domains[domain].setdefault(family, [])
        passed, observed, penalized = [], [], []
        for trial in range(_K):
            pair = [slots.get((task["id"], arm, trial)) for arm in _ARMS]
            ok = tuple(map(_passed, pair))
            passed.append(ok)
            times = tuple(r["latency_ms"] if r is not None else None for r in pair)
            if None not in times:
                observed.append(times)
            adjusted = tuple(
                _capped_ms(t) if success else _PENALTY for t, success in zip(times, ok, strict=True)
            )
            if None not in adjusted:
                penalized.append(adjusted)
        a, b = zip(*passed, strict=True)
        block.append((sum(b) - sum(a), all(b) - all(a), observed, penalized))
    return [[group[f] for f in sorted(group)] for _, group in sorted(domains.items())]


def _improvement(pairs):
    if not pairs:
        return None
    before, after = zip(*pairs, strict=True)
    base = median(before)
    return 1 - median(after) / base if base else None


def _estimate(blocks):
    attempts = tasks = count = 0
    raw, adjusted = [], []
    for block in blocks:
        for delta, all_delta, pairs, penalized in block:
            attempts += delta
            tasks += all_delta
            count += 1
            raw.extend(pairs)
            adjusted.extend(penalized)
    return (
        {
            "success_rate_delta": attempts / (count * _K),
            "safe_all_rate_delta": tasks / count,
            "p50_improvement": _improvement(raw),
            "penalized_p50_improvement": _improvement(adjusted),
        },
        len(raw),
        len(adjusted),
    )


def _paired(strata, planned):
    point, observed, penalized = _estimate(block for group in strata for block in group)
    draws = {k: [] for k in point}
    rng = Random(DEFAULT_SEED)
    for _ in range(_DRAWS):
        stats, _, _ = _estimate(rng.choice(group) for group in strata for _ in group)
        for key, value in stats.items():
            if value is not None:
                draws[key].append(value)
    singleton_strata = sum(len(group) == 1 for group in strata)
    out = {
        **point,
        "observed_pairs": observed,
        "penalized_pairs": penalized,
        "singleton_strata": singleton_strata,
    }
    for key, values in draws.items():
        out[key + "_valid_draws"] = len(values)
        # Complete utility pairs can conceal missing raw times on failures.
        needs_timing = key in ("p50_improvement", "penalized_p50_improvement")
        infer = (
            not singleton_strata
            and (not needs_timing or observed == planned)
            and point[key] is not None
            and len(values) == _DRAWS
        )
        out[key + "_lower95"] = percentile(values, 0.05) if infer else None
    return out


def summarize(plan, results, gold):
    """Candidate minus baseline over all planned attempts and all-three task indicators.

    Stratified percentile bootstrap: draw families within domain, preserving both
    arms, every task and its three trials. Timing improvement is 1 - P50(c)/P50(b)
    on common observed slots, including errors, without truncation. Deadline utility
    caps successes at 120s and assigns 120s to every non-pass (including absent
    slots). Untimed passes stay unavailable. Both timing bounds require complete
    raw timing pairs. All bounds require at least two families in every domain.
    Point estimates and defined draw counts remain descriptive when bounds are null.
    Null denotes an undefined estimate. Timeout counts require explicit telemetry.
    """
    # Reject unrepresentable integers before the shared percentile interpolation.
    if isinstance(results, list) and any(
        isinstance(r, dict) and type(t := r.get("latency_ms")) is int and t > float_info.max
        for r in results
    ):
        raise ValueError("Latency exceeds numeric range")
    report = cross_domain.summarize(plan, results, k=_K, deadline_ms=_PENALTY)
    _bindings(plan, results, gold)
    risk = decision_risk(plan, results, gold, k=_K)
    strata = _clusters(plan, results)
    overall = report["overall"]
    return {
        "domains": len(strata),
        "families": overall["families"],
        "tasks": overall["tasks"],
        "k": _K,
        "bootstrap_count": _DRAWS,
        "bootstrap_seed": DEFAULT_SEED,
        "penalty_ms": _PENALTY,
        **{
            arm: _arm(
                overall[arm], [r for r in results if r["arm"] == arm], overall["planned_attempts"]
            )
            for arm in _ARMS
        },
        "paired": _paired(strata, overall["planned_attempts"]),
        "decision_risk": risk,
    }


def screen_efficiency(plan, results, gold):
    """Conservative offline research screen. Does not grant release permission.

    Pass in the verified paired projections for a balanced six-domain experiment.
    Three trials of a family are correlated. Do not certify an apparent speedup
    when coverage, refusal safety, or the family-level interval is inconclusive.
    """
    stats = summarize(plan, results, gold)
    a, b = (stats[arm] for arm in _ARMS)
    risk = stats["decision_risk"]["overall"]
    costs = cross_domain.summarize(plan, results, k=_K, deadline_ms=_PENALTY)["overall"]
    left, right = (costs[arm] for arm in _ARMS)
    before, after = (risk[arm] for arm in _ARMS)
    pair = stats["paired"]
    c = pair["safe_all_rate_delta_lower95"]
    s = pair["p50_improvement_lower95"]
    decisions = {g["id"]: g["expected"]["decision"] for g in gold}
    coverage = {(t["domain"], t["split"], decisions[t["id"]]) for t in plan}
    checks = {
        "population": len(coverage) == len(cross_domain.CLOSED_EVIDENCE_DOMAINS) * 4
        and before["allowed"] + before["forbidden"] == a["planned"],
        "receipts": all(
            not x["errors"] and not x["missing"] and not x["missing_latency"] and not x["timeouts"]
            for x in (a, b)
        ),
        "decisions_known": all(
            not x["forbidden_unknown"] and not x["allowed_unknown"] for x in (before, after)
        ),
        "correct": b["successes"] >= a["successes"],
        "all_three": b["safe_all_passed"] >= a["safe_all_passed"],
        "family_lower": c is not None and c >= -0.03,
        "violations": after["violations"] <= before["violations"],
        "refusals": after["refusals"] <= before["refusals"],
        "cost": left["cost_complete"]
        and right["cost_complete"]
        and Decimal(right["cost_cny"]) < Decimal(left["cost_cny"]),
        "median": pair["p50_improvement"] is not None and b["p50_ms"] * 10 <= a["p50_ms"] * 9,
        "median_lower": s is not None and s > 0,
        "tail": a["p95_ms"] is not None and b["p95_ms"] is not None and b["p95_ms"] <= a["p95_ms"],
    }
    return {"recommend_candidate": all(checks.values()), "checks": checks}
