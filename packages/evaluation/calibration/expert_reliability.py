"""Anonymous binary panel diagnostics with paired family resampling."""

from collections import defaultdict
from math import fsum
from random import Random
from statistics import quantiles
from typing import NamedTuple

from packages.evaluation.calibration.expert_pairs import _validated

_DRAWS = 2000


class _Cluster(NamedTuple):
    items: int
    judged: int
    human: float
    model: float
    yes: int
    no: int
    discordant: float


def _cluster(rows):
    human, model, discordant = [], [], []
    yes = no = 0
    for _, p, n, decision in rows:
        r = n - p
        yes += p
        no += r
        # Each vote contributes once to the coincidence matrix, regardless
        # of how many other voters it could be paired with on this item.
        discordant.append(2 * p * r / (n - 1))
        human.append((p * (p - 1) + r * (r - 1)) / (n * (n - 1)))
        if decision in ("PASS", "REJECT"):
            model.append((p if decision == "PASS" else r) / n)
    return _Cluster(len(rows), len(model), fsum(human), fsum(model), yes, no, fsum(discordant))


def _estimate(sample):
    items = sum(c.items for c in sample)
    human = fsum(c.human for c in sample) / items
    model = fsum(c.model for c in sample) / items
    yes = sum(c.yes for c in sample)
    no = sum(c.no for c in sample)
    # Expected off-diagonal count under random pairing without replacement.
    expected = 2 * yes * no / (yes + no - 1)
    observed = fsum(c.discordant for c in sample)
    return {
        "krippendorff_alpha": 1 - observed / expected if expected else None,
        "human_pairwise_agreement": human,
        "model_vs_single_agreement": model,
        "model_minus_human": model - human,
        "coverage": sum(c.judged for c in sample) / items,
    }


def _interval(values, draws):
    bounds = None
    if len(values) >= 2:
        cuts = quantiles(values, n=40, method="inclusive")
        bounds = [cuts[0], cuts[-1]]
    return {
        "ci95": bounds,
        "defined_draws": len(values),
        "defined_fraction": len(values) / draws if draws else None,
    }


def compare_reliability(plan, predictions, *, seed=7) -> dict:
    """Estimate nominal human alpha and item-weighted agreement diagnostics.

    Uses expert_pairs validation (at least two votes per item). Missing
    predictions and abstentions score zero, including on tied items.
    Each replicate draws G whole families with replacement from the G
    sorted families. Recompute all denominators and the paired
    difference on that same draw. Alpha intervals condition on nonzero
    expected disagreement. A single family supports point estimates only.
    """
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("Expected an unsigned 64-bit integer seed")
    rows = _validated(plan, predictions)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[0]].append(row)
    clusters = [_cluster(grouped[key]) for key in sorted(grouped)]
    estimates = _estimate(clusters)
    draws = _DRAWS if len(clusters) > 1 else 0
    rng = Random(seed)
    distributions = {key: [] for key in estimates}
    for _ in range(draws):
        sample = rng.choices(clusters, k=len(clusters))
        for key, value in _estimate(sample).items():
            if value is not None:
                distributions[key].append(value)

    return {
        "diagnostic_only": True,
        "items": len(rows),
        "families": len(clusters),
        "votes": sum(c.yes + c.no for c in clusters),
        "judged": sum(c.judged for c in clusters),
        "missing": sum(row[3] is None for row in rows),
        "abstained": sum(row[3] == "ABSTAIN" for row in rows),
        "unjudged_policy": "zero_credit",
        **estimates,
        "bootstrap": {
            "method": "paired_family_percentile_inclusive",
            "seed": seed,
            "draws": draws,
            "assumption": "IID_FAMILIES_UNVERIFIED",
            "undefined_policy": "conditional_on_defined",
            "intervals": {k: _interval(v, draws) for k, v in distributions.items()},
        },
    }
