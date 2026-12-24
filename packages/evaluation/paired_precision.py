"""Fixed-endpoint sensitivity checks for paired three-repeat comparisons.

One *independent* family per task is an explicit design assumption, not something
that can be inferred from distinct string IDs. No output here authorizes release.
"""

from fractions import Fraction
from math import expm1, log, prod

from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.repeat_movement import summarize_movement

_MARGIN = Fraction(3, 100)
_STAKES = tuple(map(Fraction, ("1/8", "1/4", "1/2", "3/4", "1")))
_THRESHOLD = 20


def _product_test(records: list[tuple[int, int, int]], *, macro: bool) -> dict:
    """Conservative test of a weighted expected difference <= -0.03.

    For each fixed stake, multiply nonnegative affine factors in the independent
    family differences. Under H0 their expectations average at most one. AM-GM
    and independence bound the product expectation by one; averaging the five
    predeclared products preserves that bound. Markov gives the 5% threshold.
    No optional stopping, independence within a family, or normal approximation.
    """
    size = sum(n for n, _, _ in records)
    smallest = min(n for n, _, _ in records)

    def one(group, stake):
        n, wins, losses = group
        # weight_i/max(weight); macro divides a domain's weight among its tasks.
        ratio = Fraction(smallest, n) if macro else Fraction(1)
        b = stake * ratio / (1 - _MARGIN)
        return (
            (1 + b * (1 + _MARGIN)) ** wins
            * (1 - b * (1 - _MARGIN)) ** losses
            * (1 + b * _MARGIN) ** (n - wins - losses)
        )

    mean = sum(prod(one(r, s) for r in records) for s in _STAKES) / len(_STAKES)
    no_losses = all(losses == 0 for _, _, losses in records)
    max_weight = 1 / (smallest * len(records) if macro else size)
    return {
        "e_value": float(mean),
        "reject_noninferiority_null": mean >= _THRESHOLD,
        "zero_loss_upper_95": -expm1(log(0.05) * max_weight) if no_losses else None,
    }


def paired_precision(plan: list[dict], results: list[dict]) -> dict:
    """Eight fixed domains. Do not substitute an incomplete-case subpopulation."""
    report = summarize_movement(plan, results, k=3)
    blocks = report["by_domain"]
    if (
        set(blocks) != set(EXPANDED_EVIDENCE_DOMAINS)
        or len(plan) > 512
        or len({normalized_identity(r["family_id"]) for r in plan}) != len(plan)
    ):
        raise ValueError("Expected eight domains and up to 512 distinct family units")
    output = {
        "method": "fixed-paired-mixture-v1",
        "margin": float(_MARGIN),
        "threshold": _THRESHOLD,
        "families": len(plan),
        "independence_assumed": True,
        "complete_families": report["overall"]["complete_tasks"],
        "joint_signal": None,
        "equal_families": None,
        "equal_domains": None,
        "constant_within_domains": None,
        "by_domain": {},
    }
    if output["complete_families"] != len(plan):
        return output
    records = []
    for domain, group in blocks.items():
        stats = group["complete"]
        wins = stats["repaired_from_unstable"] + stats["repaired_from_all_failed"]
        losses = stats["lost_to_unstable"] + stats["lost_to_all_failed"]
        ties = group["tasks"] - wins - losses
        output["by_domain"][domain] = {
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "constant": max(wins, losses, ties) == group["tasks"],
        }
        records.append((group["tasks"], wins, losses))
    output["constant_within_domains"] = all(r["constant"] for r in output["by_domain"].values())
    output["equal_families"] = _product_test(records, macro=False)
    output["equal_domains"] = _product_test(records, macro=True)
    output["joint_signal"] = all(
        output[k]["reject_noninferiority_null"] for k in ("equal_families", "equal_domains")
    )
    return output
