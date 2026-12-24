"""Aggregate binary expert calibration. No identifiers leave this module."""

from collections.abc import Mapping
from math import exp, fsum, lgamma, log, log1p

from packages.evaluation.calibration.metrics import _upper_95, agreement, cohen_kappa, macro_f1
from packages.evaluation.calibration.panel_agreement import _digest, _fields

_LABELS = ("PASS", "REJECT")


def _validated(plan, predictions):
    if type(plan) is not list or not plan or not isinstance(predictions, Mapping):
        raise ValueError("Expected a nonempty list and a prediction mapping")
    items = {}
    for row in plan:
        _fields(row, ("item_hash", "family_hash", "votes"))
        item = _digest(row["item_hash"])
        if item in items:
            raise ValueError("Repeated item")
        votes = row["votes"]
        if (
            type(votes) is not list
            or len(votes) < 2
            or any(type(v) is not str or v not in _LABELS for v in votes)
        ):
            raise ValueError("Expected at least two binary votes")
        items[item] = (_digest(row["family_hash"]), votes.count("PASS"), len(votes))

    indexed = {}
    for key, value in predictions.items():
        item = _digest(key)
        if item not in items or item in indexed:
            raise ValueError("Unknown or repeated prediction")
        if value is not None and (type(value) is not str or value not in (*_LABELS, "ABSTAIN")):
            raise ValueError("Invalid prediction")
        indexed[item] = value
    return [(*counts, indexed.get(item)) for item, counts in items.items()]


def _rate(n, d):
    return n / d if d else None


def _family_upper(n, errors):
    if n <= 500 or errors in (0, n):
        return _upper_95(n, errors)
    # The shared helper assumes <=500 rows. For larger panels sum the lower
    # binomial tail backwards from its largest term to avoid overflowing comb.
    lo, hi = errors / n, 1.0
    coefficient = lgamma(n + 1) - lgamma(errors + 1) - lgamma(n - errors + 1)
    for _ in range(60):
        p = (lo + hi) / 2
        if p == lo or p == hi:
            break
        term = exp(coefficient + errors * log(p) + (n - errors) * log1p(-p))
        total = term
        for i in range(errors, 0, -1):
            term *= i * (1 - p) / ((n - i + 1) * p)
            if total + term == total:
                break
            total += term
        if total > 0.05:
            lo = p
        else:
            hi = p
    return hi


def _summary(rows):
    matrix = {label: dict.fromkeys(_LABELS, 0) for label in _LABELS}
    support = dict.fromkeys(_LABELS, 0)
    human, model = [], []
    truth, predicted = [], []
    negatives, errors, unresolved = set(), set(), set()
    missing = abstained = ties = 0
    for family, yes, n, decision in rows:
        no = n - yes
        human.append((yes * (yes - 1) + no * (no - 1)) / (n * (n - 1)))
        if decision is None:
            missing += 1
        elif decision == "ABSTAIN":
            abstained += 1
        else:
            model.append((yes if decision == "PASS" else no) / n)

        if yes == no:
            ties += 1
            continue
        winner = "PASS" if yes > no else "REJECT"
        support[winner] += 1
        if winner == "REJECT":
            negatives.add(family)
            if decision == "PASS":
                errors.add(family)
            elif decision != "REJECT":
                unresolved.add(family)
        if decision in _LABELS:
            truth.append(winner)
            predicted.append(decision)
            matrix[winner][decision] += 1

    size = len(rows)
    matches = sum(matrix[label][label] for label in _LABELS)
    false_pass = matrix["REJECT"]["PASS"]
    false_reject = matrix["PASS"]["REJECT"]
    return {
        "items": size,
        "judged": len(model),
        "missing": missing,
        "abstained": abstained,
        "coverage": _rate(len(model), size),
        "ties": ties,
        "tie_rate": _rate(ties, size),
        "human_pairwise_agreement": _rate(fsum(human), size),
        "model_vs_single_agreement": _rate(fsum(model), size),
        "majority": {
            "items": size - ties,
            "support": support,
            "matrix": matrix,
            "paired": len(truth),
            "coverage": _rate(len(truth), size - ties),
            "plan_agreement": _rate(matches, size),
            "agreement": agreement(truth, predicted),
            "cohen_kappa": cohen_kappa(truth, predicted),
            "macro_f1": macro_f1(truth, predicted),
            "false_pass": false_pass,
            "false_pass_rate": _rate(false_pass, support["REJECT"]),
            "false_reject": false_reject,
            "false_reject_rate": _rate(false_reject, support["PASS"]),
        },
        "family_error_pass_diagnostics": {
            "reject_count": len(negatives),
            "error_pass_count": len(errors),
            "error_pass_rate": _rate(len(errors), len(negatives)),
            "upper_95": _family_upper(len(negatives), len(errors)),
            "unresolved_count": len(unresolved - errors),
            "worst_case_upper_95": _family_upper(len(negatives), len(errors | unresolved)),
            "method": "clopper_pearson_one_sided",
            "assumption": "IID_BERNOULLI_UNVERIFIED",
        },
    }


def compare_experts(plan, predictions) -> dict:
    """Compare anonymous binary votes with one model decision per planned item.

    Items have equal weight. Draw two distinct voters for human agreement and
    one for model agreement. Missing keys, None and ABSTAIN earn zero credit.
    Ties enter both comparisons and earn zero majority plan credit. Majority
    agreement, Cohen's kappa and macro F1 use paired binary labels only.
    Directional rates count explicit opposite decisions over all items with
    that majority. A negative family fails once on any such false pass. The
    worst-case bound also treats uncovered negatives as potential passes.
    Undefined statistics are None. High consensus means at least 80% support.
    """
    rows = _validated(plan, predictions)
    high, low = [], []
    for row in rows:
        _, yes, n, _ = row
        group = high if 5 * max(yes, n - yes) >= 4 * n else low
        group.append(row)
    return {
        "diagnostic_only": True,
        "overall": _summary(rows),
        "high_consensus": _summary(high),
        "low_consensus": _summary(low),
    }
