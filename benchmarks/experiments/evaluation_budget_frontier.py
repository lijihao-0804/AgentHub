"""Offline paired budget replay. CLI uses synthetic DEV only, never release evidence."""

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from hashlib import sha256
from math import ceil
from random import Random
from statistics import mean

from packages.evaluation.datasets.families import normalized_identity

Key = tuple[str, str, int]


@dataclass(frozen=True)
class Plan:
    arms: tuple[str, ...]
    families: tuple[str, ...]
    repeats: int
    currency: str
    placebo: tuple[str, str]

    def __post_init__(self):
        for name in ("arms", "families", "placebo"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for ids in (self.arms, self.families):
            if (
                not ids
                or any(not isinstance(x, str) or not x or x != x.strip() for x in ids)
                or len({normalized_identity(x) for x in ids}) != len(ids)
            ):
                raise ValueError("require unique nonempty planned IDs")
        if (
            len(self.placebo) != 2
            or len(set(self.placebo)) != 2
            or not set(self.placebo) <= set(self.arms)
        ):
            raise ValueError("invalid placebo pair")
        if type(self.repeats) is not int or self.repeats < 1 or not self.currency:
            raise ValueError("invalid repetition count or currency")

    def keys(self, arms, families) -> Iterator[Key]:
        for family in families:
            for arm in arms:
                for rep in range(self.repeats):
                    yield arm, family, rep


@dataclass(frozen=True)
class Cell:
    key: Key
    success: bool
    violation: bool
    timeout: bool
    elapsed_ms: int
    runtime: int  # whole micro-units, including failures
    evaluation: int  # incremental judge/simulator charge
    currency: str

    @property
    def compliant(self):
        return self.success is True and self.violation is False and self.timeout is False

    @property
    def bill(self):
        return self.runtime + self.evaluation


def validate(plan: Plan, rows: Iterable[Cell]) -> dict[Key, Cell]:
    pending = set(plan.keys(plan.arms, plan.families))
    matrix = {}
    for row in rows:
        if row.key not in pending or type(row.key[2]) is not int:
            raise ValueError("duplicate or unplanned cell")
        pending.remove(row.key)
        if (
            row.currency != plan.currency
            or any(
                type(v) is not int or v < 0 for v in (row.runtime, row.evaluation, row.elapsed_ms)
            )
            or not row.bill
        ):
            raise ValueError("invalid metering or currency")
        if any(type(v) is not bool for v in (row.success, row.violation, row.timeout)):
            raise ValueError("unknown outcome flag")
        matrix[row.key] = row
    if pending:
        raise ValueError(f"missing {len(pending)} planned cells")
    return matrix


@dataclass(frozen=True)
class Score:
    reliable: int
    cost: Fraction | None
    violations: int
    timeouts: int
    p95_ms: int


def score(plan, visible, arm, families):
    rows = [visible[k] for k in plan.keys([arm], families)]
    successes = sum(r.compliant for r in rows)
    reliable = sum(all(visible[k].compliant for k in plan.keys([arm], [f])) for f in families)
    return Score(
        reliable,
        Fraction(sum(r.runtime for r in rows), successes) if successes else None,
        sum(r.violation for r in rows),
        sum(r.timeout for r in rows),
        sorted(r.elapsed_ms for r in rows)[ceil(0.95 * len(rows)) - 1],
    )


def frontier(scores: dict[str, Score]) -> set[str]:
    feasible = {a: s for a, s in scores.items() if not s.violations and s.cost is not None}
    return {
        a
        for a, s in feasible.items()
        if not any(
            t.reliable >= s.reliable
            and t.cost <= s.cost
            and (t.reliable > s.reliable or t.cost < s.cost)
            for t in feasible.values()
        )
    }


def _survivors(scores, priority):
    # Pareto layers, then reliability, cost and a preassigned random tie-break.
    keep = []
    remaining = dict(scores)
    while layer := frontier(remaining):
        keep.extend(sorted(layer, key=lambda a: (-scores[a].reliable, scores[a].cost, priority[a])))
        for arm in layer:
            del remaining[arm]
    return keep[: ceil(len(scores) / 2)]


def _schedule(plan, order, staged, priority, visible):
    active = list(plan.arms)
    deferred = []
    for i, family in enumerate(order):
        if staged and i in (5, 14) and len(active) > 1:
            scores = {a: score(plan, visible, a, order[:i]) for a in active}
            keep = _survivors(scores, priority)
            if keep:
                deferred.append(([a for a in active if a not in keep], i))
                active = keep
        yield active, family
    # Restore a deferred tier only after it has caught up with the leaders.
    for arms, start in reversed(deferred):
        for family in order[start:]:
            yield arms, family


@dataclass(frozen=True)
class Replay:
    cap: int
    spent: int
    planned: int
    observed: int
    paired_families: int
    eligible: tuple[str, ...]
    selected: tuple[str, ...]
    precision: float | None
    recall: float | None
    placebo_split: bool
    coverage: dict[str, int]
    reliable_counts: dict[str, int]
    planned_reliability_bounds: dict[str, tuple[float, float]]


def _search(plan, matrix, seed, staged, cap):
    order = list(plan.families)
    rng = Random(seed)
    rng.shuffle(order)
    priority = {a: rng.random() for a in plan.arms}
    visible = {}
    coverage = dict.fromkeys(plan.arms, 0)
    spent = 0
    for arms, family in _schedule(plan, order, staged, priority, visible):
        keys = list(plan.keys(arms, [family]))
        # The offline meter may inspect the invoice, never expose a rejected batch.
        charge = sum(matrix[k].bill for k in keys)
        if spent + charge > cap:
            break
        spent += charge
        visible.update((k, matrix[k]) for k in keys)
        for arm in arms:
            coverage[arm] += 1
    depth = max(coverage.values())
    scores = {a: score(plan, visible, a, order[:n]) for a, n in coverage.items() if n}
    paired = {a: s for a, s in scores.items() if coverage[a] == depth}
    selected = frontier(paired)
    return spent, coverage, scores, paired, selected, visible


@dataclass(frozen=True)
class Exploration:
    plan: Plan
    sample_ids: tuple[str, ...]  # one per family in plan order, including masked families
    spec_ids: tuple[tuple[str, str], ...]
    baseline: str
    candidate: str
    cap: int
    seed: int
    policy: str
    runtime: int
    evaluation: int
    selection_digest: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "sample_ids", tuple(self.sample_ids))
        object.__setattr__(self, "spec_ids", tuple(tuple(pair) for pair in self.spec_ids))
        if self.selection_digest is None:
            object.__setattr__(self, "selection_digest", self.digest)

    @property
    def digest(self):
        payload = asdict(self)
        del payload["selection_digest"]
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def explore(
    plan: Plan,
    rows: Iterable[Cell],
    *,
    sample_ids: Iterable[str],
    spec_ids: Mapping[str, str],
    baseline: str,
    cap: int,
    seed: int = 0,
    policy: str = "staged",
) -> Exploration:
    """Lock one challenger using only revealed cells. No full-matrix oracle metrics."""
    samples = tuple(sample_ids)
    spec_ids = dict(spec_ids)
    if set(spec_ids) != set(plan.arms) or not all(
        isinstance(v, str) and v and v == v.strip() for v in spec_ids.values()
    ):
        raise ValueError("require a frozen spec ID for each arm")
    specs = tuple(sorted(spec_ids.items()))
    if (
        len(samples) != len(plan.families)
        or not all(isinstance(s, str) and s.strip() == s and s for s in samples)
        or len({normalized_identity(s) for s in samples}) != len(samples)
    ):
        raise ValueError("require one unique sample ID per exploration family")
    if baseline not in plan.arms or policy not in ("uniform", "staged"):
        raise ValueError("invalid baseline or policy")
    if type(cap) is not int or cap < 0 or type(seed) is not int:
        raise ValueError("invalid exploration cap or seed")
    plan = replace(
        plan, arms=tuple(plan.arms), families=tuple(plan.families), placebo=tuple(plan.placebo)
    )
    spent, _, scores, _, selected, visible = _search(
        plan, validate(plan, rows), seed, policy == "staged", cap
    )
    options = {
        arm
        for arm in selected
        if normalized_identity(spec_ids[arm]) != normalized_identity(spec_ids[baseline])
    }
    if not options:
        raise ValueError("no eligible challenger within exploration budget")
    candidate = min(options, key=lambda a: (-scores[a].reliable, a))
    runtime = sum(row.runtime for row in visible.values())
    return Exploration(
        plan, samples, specs, baseline, candidate, cap, seed, policy, runtime, spent - runtime
    )


def replay(plan: Plan, rows: Iterable[Cell], seed: int, policy: str, percent: int) -> Replay:
    """Mask a complete matrix. Only compare arms on identical family prefixes."""
    if policy not in ("uniform", "staged") or type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError("invalid policy or budget")
    matrix = validate(plan, rows)
    cap = sum(r.bill for r in matrix.values()) * percent // 100
    spent, coverage, scores, paired, selected, _ = _search(
        plan, matrix, seed, policy == "staged", cap
    )
    # Unmask for evaluation only after selection has finished.
    truth = frontier({a: score(plan, matrix, a, plan.families) for a in plan.arms})
    hits = len(selected & truth)
    reliable = {a: scores[a].reliable if a in scores else 0 for a in plan.arms}
    total = len(plan.families)
    return Replay(
        cap,
        spent,
        len(matrix),
        sum(coverage.values()) * plan.repeats,
        max(coverage.values()),
        tuple(sorted(paired)),
        tuple(sorted(selected)),
        hits / len(selected) if selected else None,
        hits / len(truth) if truth else None,
        len(selected.intersection(plan.placebo)) == 1,
        coverage,
        reliable,
        {a: (k / total, (k + total - coverage[a]) / total) for a, k in reliable.items()},
    )


# Identical operating parameters for A and B, independent per-trial noise.
SPECS = ((79, 10), (79, 10), (72, 7), (82, 13), (85, 17), (90, 24), (76, 14), (95, 8))


def synthetic(seed=20261221, prefix="dev", *, control=False):
    plan = Plan(tuple("ABCDEFGH"), tuple(f"{prefix}-{i}" for i in range(30)), 3, "SYN", ("A", "B"))
    rng = Random(seed)
    rows = []
    for family in plan.families:
        difficulty = rng.randint(-12, 12)
        for arm, (quality, price) in zip(plan.arms, SPECS, strict=True):
            if control:
                quality, price = SPECS[0]
            for rep in range(plan.repeats):
                timeout = rng.randrange(100) < 2
                rows.append(
                    Cell(
                        (arm, family, rep),
                        rng.randrange(100) < quality - difficulty,
                        not control and arm == "H" and family == plan.families[17] and rep == 1,
                        timeout,
                        2000 if timeout else rng.randint(100, 1500),
                        price + rng.randrange(4),
                        5,
                        plan.currency,
                    )
                )
    return plan, rows


def swap_placebo(plan, rows, seed):
    """Exchange the two equivalent labels by whole family, never by outcome."""
    rng = Random(seed)
    flips = {f for f in plan.families if rng.getrandbits(1)}
    a, b = plan.placebo
    swap = {a: b, b: a}
    return [
        replace(row, key=(swap[arm], family, rep)) if family in flips and arm in swap else row
        for row in rows
        for arm, family, rep in [row.key]
    ]


def _confirmation(candidate, control, *, null_seed=None):
    seed = 20261223 if control else 20261222
    if null_seed is not None:
        seed = 40000 + 2 * null_seed + int(control)
    plan, rows = synthetic(
        seed, "control" if control else "target", control=control or null_seed is not None
    )
    matrix = validate(plan, rows)
    arms = ("A", candidate)
    paired = [matrix[k] for k in plan.keys(arms, plan.families)]
    deltas = []
    for f in plan.families:
        base, new = [all(matrix[k].compliant for k in plan.keys([a], [f])) for a in arms]
        deltas.append(int(new) - int(base))
    rng = Random(419)
    draws = sorted(sum(rng.choices(deltas, k=len(deltas))) / len(deltas) for _ in range(10_000))
    return dict(
        delta=mean(deltas),
        interval=[draws[249], draws[9749]],
        gains=deltas.count(1),
        losses=deltas.count(-1),
        spend=sum(r.bill for r in paired),
        violations=sum(r.violation for r in paired),
    )


def _confirm(pilot, null_seed=None):
    options = [a for a in pilot["selected"] if a not in ("A", "B")]
    if not options:
        return None
    candidate = min(options, key=lambda a: (-pilot["reliable_counts"][a], a))
    target = _confirmation(candidate, False, null_seed=null_seed)
    control = _confirmation(candidate, True, null_seed=null_seed)
    return dict(
        candidate=candidate,
        target=target,
        control=control,
        supported=target["interval"][0] > 0
        and control["interval"][0] >= -0.02
        and not (target["violations"] or control["violations"]),
    )


def study():
    plan, rows = synthetic()
    matrix = validate(plan, rows)
    scores = {a: score(plan, matrix, a, plan.families) for a in plan.arms}
    runs = {}
    null_trials = []
    for seed in range(20):
        # Entire screen and both follow-up strata use baseline parameters.
        null_plan, null_rows = synthetic(30000 + seed, "null", control=True)
        null_pilot = replay(
            null_plan, swap_placebo(null_plan, null_rows, seed + 2000), seed, "staged", 60
        )
        null_trials.append(_confirm(asdict(null_pilot), seed))
        swapped = swap_placebo(plan, rows, seed + 1000)
        for pct in (30, 60, 100):
            for policy in ("uniform", "staged"):
                result = replay(plan, rows, seed, policy, pct)
                null = replay(plan, swapped, seed, policy, pct)
                runs[f"{policy}-{pct}-{seed}"] = dict(
                    **asdict(result),
                    swapped_split=null.placebo_split,
                    unsafe_selected="H" in result.selected,
                )

    # One fixed pilot screen. Lock before generating any new confirmation families.
    pilot = runs["staged-60-0"]
    confirmation = _confirm(pilot)

    summary = {}
    for policy in ("uniform", "staged"):
        for pct in (30, 60, 100):
            group = [runs[f"{policy}-{pct}-{seed}"] for seed in range(20)]
            averages = {}
            for field in (
                "spent",
                "observed",
                "paired_families",
                "precision",
                "recall",
                "placebo_split",
                "swapped_split",
                "unsafe_selected",
            ):
                values = [r[field] for r in group if r[field] is not None]
                averages[field] = mean(values) if values else None
            summary[f"{policy}-{pct}"] = dict(
                **averages, cap=group[0]["cap"], empty=sum(not r["selected"] for r in group)
            )
    return dict(
        scope="SYNTHETIC_DEV_ONLY",
        plan=asdict(plan),
        specs=SPECS,
        matrix_sha256=sha256(
            json.dumps([asdict(r) for r in rows], sort_keys=True).encode()
        ).hexdigest(),
        reference=sorted(frontier(scores)),
        scores={
            a: {**asdict(s), "cost": float(s.cost) if s.cost is not None else None}
            for a, s in scores.items()
        },
        summary=summary,
        null_trials=null_trials,
        confirmation=confirmation,
        runs=runs,
    )


if __name__ == "__main__":
    print(json.dumps(study(), sort_keys=True, allow_nan=False))
