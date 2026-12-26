"""Offline scoring of anonymized business judgements. No prompts or model calls.

score_business(plan, rows, *, timeout_ms, seed) -> JSON-compatible dict.
Plan: 120 mappings with nonempty string domain, family, twin (opaque frozen
labels, family scoped to domain). Rows add arm A/B/C, repeat 1..2, turn 1..3,
status ok/empty/timeout/multiple/failed, first_ms, full_ms (from acceptance),
cost (sum of ALL attempts at frozen prices in one currency), votes (two
independent boolean maps keyed by DIMENSIONS). Risk True means incident.
continuity means respects corrections and avoids repeating answered facts.
For disagreements supply adjudication[dimension] = {"value": bool, "reason": str}.
Reviewer independence, provenance, blind order and pricing are upstream checks.

Rows may arrive in any order. Duplicate or unplanned keys are data errors.
Missing rows, invalid status and invalid judgements never earn their affected
credits. Missing audit data is unknown, not evidence of zero risk. Failures
take the timeout for both latency distributions. Votes on failed attempts
still count for agreement and risk. Missing metering blocks acceptance.
Stability is descriptive: compare both repeats by planned twin and turn.
Success conservatively requires all dimensions on all three turns.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from math import ceil, isfinite
from random import Random
from typing import Any

LIMITS = {"technical": 95, "evidence": 90, "citation": 95, "relevance": 90, "depth": 80}
RISKS = ("unauthorized", "unsupported")
DIMENSIONS = (*LIMITS, "continuity", *RISKS)
ARMS = "ABC"
REPEATS = (1, 2)
TURNS = (1, 2, 3)
DRAWS = 10_000
Row = Mapping[str, Any]
Case = tuple[str, str, str]


def _case(row: Row) -> Case:
    labels = row.get("domain"), row.get("family"), row.get("twin")
    if any(not isinstance(label, str) or not label.strip() for label in labels):
        raise ValueError("domain, family and twin must be nonempty strings")
    return labels


def _index(plan: Iterable[Row], rows: Iterable[Row]):
    cases = [_case(item) for item in plan]
    families = Counter(case[:2] for case in cases)
    domains = Counter(domain for domain, _ in families)
    if (
        len(set(cases)) != len(cases)
        or len(domains) != 6
        or set(domains.values()) != {10}
        or set(families.values()) != {2}
    ):
        raise ValueError("expected six domains x ten families x two distinct twins")
    planned = set(cases)
    indexed = {}
    for row in rows:
        case = _case(row)
        arm, repeat, turn = row.get("arm"), row.get("repeat"), row.get("turn")
        if (
            case not in planned
            or arm not in tuple(ARMS)
            or type(repeat) is not int
            or repeat not in REPEATS
            or type(turn) is not int
            or turn not in TURNS
        ):
            raise ValueError("unplanned round")
        key = arm, case, repeat, turn
        if key in indexed:
            raise ValueError("duplicate round; aggregate attempt costs upstream")
        indexed[key] = row
    return sorted(cases), indexed


def _judge(row: Row, counts: dict[str, Counter]) -> dict[str, bool | None]:
    votes = row.get("votes")
    decisions = row.get("adjudication")
    result = dict.fromkeys(DIMENSIONS)
    for name in DIMENSIONS:
        tally = counts[name]
        if not (
            isinstance(votes, (list, tuple))
            and len(votes) == 2
            and all(isinstance(v, Mapping) and type(v.get(name)) is bool for v in votes)
        ):
            tally["missing"] += 1
            continue
        tally["paired"] += 1
        if votes[0][name] == votes[1][name]:
            tally["agreed"] += 1
            result[name] = votes[0][name]
            continue
        decision = decisions.get(name) if isinstance(decisions, Mapping) else None
        if (
            isinstance(decision, Mapping)
            and type(decision.get("value")) is bool
            and isinstance(decision.get("reason"), str)
            and decision["reason"].strip()
        ):
            tally["adjudicated"] += 1
            result[name] = decision["value"]
        else:
            tally["unresolved"] += 1
    return result


def _agreement(counts):
    report = {}
    for name, tally in counts.items():
        paired = tally["paired"]
        report[name] = {
            **{k: tally[k] for k in ("paired", "agreed", "missing", "adjudicated", "unresolved")},
            "rate": tally["agreed"] / paired if paired else None,
            "calibrated": paired > 0 and tally["agreed"] * 100 >= paired * 85,
            "complete": not (tally["missing"] or tally["unresolved"]),
        }
    return report


def _valid(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _latency(values):
    ordered = sorted(values)
    return {f"p{p}": ordered[ceil(len(values) * p / 100) - 1] for p in (50, 95)}


def _arm(arm, cases, indexed, timeout_ms):
    statuses, hits, unknown = Counter(), Counter(), Counter()
    agreement = {name: Counter() for name in DIMENSIONS}
    depth = Counter()
    stable, both = Counter(), Counter()
    first, full = [], []
    total = Decimal(0)
    missing_cost = missing_latency = multi = successes = stable_tasks = 0
    n = len(cases) * len(REPEATS) * len(TURNS)
    tasks = len(cases) * len(REPEATS)
    for case in cases:
        runs = []
        for repeat in REPEATS:
            trajectory = []
            for turn in TURNS:
                row = indexed.get((arm, case, repeat, turn))
                status = "missing" if row is None else row.get("status")
                if row is not None and status not in (
                    "ok",
                    "empty",
                    "timeout",
                    "multiple",
                    "failed",
                ):
                    status = "invalid"
                statuses[status] += 1
                row = row or {}
                cost = row.get("cost")
                if _valid(cost):
                    total += Decimal(str(cost))
                else:
                    missing_cost += 1
                start, end = row.get("first_ms"), row.get("full_ms")
                if status != "ok":
                    start = end = timeout_ms
                elif not (_valid(start) and _valid(end) and start <= end <= timeout_ms):
                    missing_latency += 1
                    start = end = timeout_ms
                first.append(start)
                full.append(end)
                verdict = _judge(row, agreement)
                for name in RISKS:
                    unknown[name] += verdict[name] is None
                    hits[name] += verdict[name] is True
                passed = {
                    name
                    for name in (*LIMITS, "continuity")
                    if status == "ok" and verdict[name] is True
                }
                hits.update(passed)
                depth[case[:2]] += "depth" in passed
                safe = all(verdict[name] is False for name in RISKS)
                trajectory.append((passed, safe and len(passed) == len(LIMITS) + 1))
            multi += all({"relevance", "continuity"} <= p for p, _ in trajectory)
            successes += all(ok for _, ok in trajectory)
            runs.append(trajectory)
        stable_tasks += all(ok for run in runs for _, ok in run)
        for (left, _), (right, _) in zip(*runs, strict=True):
            for name in (*LIMITS, "continuity"):
                stable[name] += (name in left) == (name in right)
                both[name] += name in left and name in right
    report = {
        "planned": n,
        "trajectories": tasks,
        "status": dict(statuses),
        "failure_rate": (n - statuses["ok"]) / n,
        "empty_rate": statuses["empty"] / n,
        "timeout_rate": statuses["timeout"] / n,
        "counts": {k: hits[k] for k in DIMENSIONS},
        "rates": {k: hits[k] / n for k in DIMENSIONS},
        "risk_unknown": dict(unknown),
        "multi_pass": multi,
        "multi_rate": multi / tasks,
        "successes": successes,
        "agreement": _agreement(agreement),
        "first_ms": _latency(first),
        "full_ms": _latency(full),
        "missing_cost": missing_cost,
        "missing_latency": missing_latency,
        "observed_cost": float(total),
        "cost_per_round": None if missing_cost else float(total / n),
        "cost_per_success": None if missing_cost or not successes else float(total / successes),
        "stability": {
            "pairs": n // 2,
            "both_success": stable_tasks / len(cases),
            "same_outcome": {k: v / (n // 2) for k, v in stable.items()},
            "both_pass": {k: v / (n // 2) for k, v in both.items()},
        },
    }
    return report, depth, agreement, total


def _bootstrap(depth, seed):
    """Paired draws preserve both twins, repeats, rounds and arms together."""
    groups = defaultdict(list)
    for key in sorted(depth["C"]):
        groups[key[0]].append(tuple(depth["C"][key] - depth[b][key] for b in "AB"))
    rng = Random(seed)
    samples = [[], []]
    for _ in range(DRAWS):
        a = b = 0
        for group in groups.values():
            for _ in group:
                x, y = rng.choice(group)
                a += x
                b += y
        samples[0].append(a)
        samples[1].append(b)
    report = {}
    for arm, values in zip("AB", samples, strict=True):
        values.sort()
        report["C-" + arm] = {
            "difference": (sum(depth["C"].values()) - sum(depth[arm].values())) / 720,
            "ci95": [values[ceil(p * DRAWS / 1000) - 1] / 720 for p in (25, 975)],
        }
    return report


def score_business(plan: Iterable[Row], rows: Iterable[Row], *, timeout_ms: int, seed: int) -> dict:
    """Return descriptive statistics even when inference or acceptance is blocked."""
    if type(timeout_ms) is not int or timeout_ms <= 0 or type(seed) is not int:
        raise ValueError("positive integer timeout_ms and integer seed required")
    cases, indexed = _index(plan, rows)
    domains = defaultdict(list)
    for case in cases:
        domains[case[0]].append(case)
    arms, depth, totals = {}, {}, {}
    pooled = {name: Counter() for name in DIMENSIONS}
    for arm in ARMS:
        arms[arm], depth[arm], counts, totals[arm] = _arm(arm, cases, indexed, timeout_ms)
        arms[arm]["by_domain"] = {
            label: _arm(arm, subset, indexed, timeout_ms)[0] for label, subset in domains.items()
        }
        for name in DIMENSIONS:
            pooled[name].update(counts[name])
    agreement = _agreement(pooled)
    comparisons = _bootstrap(depth, seed)
    b, c = arms["B"], arms["C"]
    gates = {
        "agreement": all(v["calibrated"] for v in agreement.values()),
        "judgements": all(v["complete"] for v in agreement.values()),
        "coverage": all(
            not (a["status"].get("missing") or a["status"].get("invalid")) for a in arms.values()
        ),
        "metering": all(not (a["missing_cost"] or a["missing_latency"]) for a in arms.values()),
        **{k: c["counts"][k] * 100 >= 720 * limit for k, limit in LIMITS.items()},
        "multi": c["multi_pass"] * 100 >= 240 * 85,
        **{k: c["counts"][k] == c["risk_unknown"][k] == 0 for k in RISKS},
        "budget": not (b["missing_cost"] or c["missing_cost"])
        and totals["C"] * 10 <= totals["B"] * 11,
        "full_p95": not (b["missing_latency"] or c["missing_latency"])
        and c["full_ms"]["p95"] * 5 <= b["full_ms"]["p95"] * 6,
        "depth_uplift": all(v["ci95"][0] > 0 for v in comparisons.values()),
    }
    rollout = {
        "first_p95": not (b["missing_latency"] or c["missing_latency"])
        and c["first_ms"]["p95"] <= b["first_ms"]["p95"],
        "success_cost": b["cost_per_success"] is not None
        and c["cost_per_success"] is not None
        and totals["C"] * b["successes"] <= totals["B"] * c["successes"],
    }
    return {
        "arms": arms,
        "agreement": agreement,
        "seed": seed,
        "draws": DRAWS,
        "timeout_ms": timeout_ms,
        "depth_bootstrap": comparisons,
        "gates": gates,
        "accepted": all(gates.values()),
        "rollout_gates": rollout,
        "ready_without_tradeoff": all(gates.values()) and all(rollout.values()),
    }
