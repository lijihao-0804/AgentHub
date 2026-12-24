"""Diagnostic-only comparison with anonymous vote counts. Never used for admission."""

import re
from collections.abc import Sequence
from math import fsum

from packages.evaluation.calibration.metrics import agreement, cohen_kappa, macro_f1

_LABELS = ("PASS", "REJECT", "INSUFFICIENT")
_MISSING = object()


def _digest(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("Invalid digest")
    return value.lower()


def _fields(record, keys):
    if (
        type(record) is not dict
        or any(type(k) is not str for k in record)
        or record.keys() != set(keys)
    ):
        raise ValueError("Invalid panel record")


def _validated(plan, predictions):
    if not isinstance(plan, Sequence) or isinstance(plan, (str, bytes, bytearray)) or not plan:
        raise ValueError("Expected a nonempty panel sequence")
    if type(predictions) is not dict:
        raise ValueError("Expected a prediction mapping")
    items = {}
    families = set()
    for row in plan:
        _fields(row, ("item_hash", "family_hash", "votes"))
        item = _digest(row["item_hash"])
        family = _digest(row["family_hash"])
        if item in items or family in families:
            raise ValueError("Repeated item or family")
        votes = row["votes"]
        _fields(votes, _LABELS)
        if any(type(n) is not int or n < 0 for n in votes.values()) or not any(votes.values()):
            raise ValueError("Expected nonnegative integer counts and at least one vote")
        items[item] = votes
        families.add(family)
    indexed = {}
    for key, prediction in predictions.items():
        item = _digest(key)
        if item not in items or item in indexed:
            raise ValueError("Unknown or repeated prediction")
        if prediction is not None and (type(prediction) is not str or prediction not in _LABELS):
            raise ValueError("Invalid prediction")
        indexed[item] = prediction
    return [(votes, indexed.get(item, _MISSING)) for item, votes in items.items()]


def _rate(n, d):
    return n / d if d else None


def _summary(rows):
    matrix = {label: dict.fromkeys(_LABELS, 0) for label in _LABELS}
    unjudged = dict.fromkeys(_LABELS, 0)
    missing = dict.fromkeys(_LABELS, 0)
    truth, predicted = [], []
    model_matches, human_matches = [], []
    ties = none_count = missing_count = 0
    for votes, decision in rows:
        total = sum(votes.values())
        if total >= 2:
            same = sum(n * (n - 1) for n in votes.values())
            human_matches.append(same / (total * (total - 1)))
        if decision is None:
            none_count += 1
        elif decision is _MISSING:
            missing_count += 1
        else:
            model_matches.append(votes[decision] / total)

        top = max(votes.values())
        winners = [label for label, n in votes.items() if n == top]
        if len(winners) != 1:
            ties += 1
            continue
        winner = winners[0]
        if decision is None:
            unjudged[winner] += 1
        elif decision is _MISSING:
            missing[winner] += 1
        else:
            matrix[winner][decision] += 1
            truth.append(winner)
            predicted.append(decision)

    support = {
        label: sum(matrix[label].values()) + unjudged[label] + missing[label] for label in _LABELS
    }
    # The binary error_pass_rate helper counts every non-REJECT as a pass.
    # Here only an explicit opposite verdict constitutes either directional error.
    false_pass = matrix["REJECT"]["PASS"]
    false_reject = matrix["PASS"]["REJECT"]
    retained = matrix["INSUFFICIENT"]["INSUFFICIENT"]
    size = len(rows)
    majority_n = size - ties
    return {
        "items": size,
        "judged": len(model_matches),
        "unjudged": none_count,
        "missing": missing_count,
        "unjudged_rate": _rate(none_count, size),
        "missing_rate": _rate(missing_count, size),
        "coverage": _rate(len(model_matches), size),
        "distribution_agreement": _rate(fsum(model_matches), size),
        "human_pairwise_agreement": _rate(fsum(human_matches), len(human_matches)),
        "human_pairwise_items": len(human_matches),
        "ties": ties,
        "majority": {
            "items": majority_n,
            "support": support,
            "matrix": matrix,
            "unjudged": sum(unjudged.values()),
            "missing": sum(missing.values()),
            "unjudged_rate": _rate(sum(unjudged.values()), majority_n),
            "missing_rate": _rate(sum(missing.values()), majority_n),
            "unjudged_by_label": unjudged,
            "missing_by_label": missing,
            "paired": len(truth),
            "coverage": _rate(len(truth), majority_n),
            "agreement": agreement(truth, predicted),
            "cohen_kappa": cohen_kappa(truth, predicted),
            "macro_f1": macro_f1(truth, predicted),
            "false_pass": false_pass,
            "false_pass_rate": _rate(false_pass, support["REJECT"]),
            "false_reject": false_reject,
            "false_reject_rate": _rate(false_reject, support["PASS"]),
            "insufficient_retained": retained,
            "insufficient_retention_rate": _rate(retained, support["INSUFFICIENT"]),
        },
    }


def compare_panel(plan, predictions) -> dict:
    """Return diagnostics only, with identical overall and consensus slice schemas.

    Sample an item uniformly, then one voter (two distinct voters for human
    agreement). Missing and explicit None earn zero model agreement. Single-vote
    items have no human pair. Ties remain in these metrics and the low slice.

    Majority means a unique plurality. Matrix rows are human, columns model.
    Agreement, kappa and macro-F1 use paired ternary votes only (F1 uses their
    label union). Error and retention denominators include every item with the
    respective winning label. Undefined rates are None. Hashes are case-insensitive.
    """
    rows = _validated(plan, predictions)
    high, low = [], []
    for row in rows:
        votes, _ = row
        group = high if 5 * max(votes.values()) >= 4 * sum(votes.values()) else low
        group.append(row)
    return {
        "diagnostic_only": True,
        "overall": _summary(rows),
        "high_consensus": _summary(high),
        "low_consensus": _summary(low),
    }
