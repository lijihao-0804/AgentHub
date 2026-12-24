"""Read-only HOLDOUT diagnostics for frozen blind calibration reports."""

from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.assigned import validate_assignment
from packages.evaluation.calibration.expert_reliability import compare_reliability
from packages.evaluation.calibration.reviews import (
    METHOD,
    Sample,
    _validate_families,
    distinct_panel_examples,
    report_hash,
)

_FIELDS = (
    "items",
    "families",
    "votes",
    "coverage",
    "krippendorff_alpha",
    "human_pairwise_agreement",
    "model_vs_single_agreement",
    "model_minus_human",
)


def _blind_inputs(run):
    data = run.review_set
    rows, families, reviews = data["samples"], data["families"], data["reviews"]
    if (
        type(rows) is not list
        or not 2 <= len(rows) <= 500
        or type(families) is not dict
        or type(reviews) is not dict
        or len(reviews) != 2
    ):
        return None

    reviewers = {UUID(actor) for actor in reviews}
    if len(reviewers) != 2 or any(
        UUID(data[role]) in reviewers for role in ("creator", "adjudicator")
    ):
        return None
    # ReviewService moves family_id out of each row after hashing the dataset.
    # Rejoin by key before checking the frozen population, including DEV.
    frozen = []
    for row in rows:
        if "family_id" in row:
            return None
        frozen.append({**row, "family_id": families[row["key"]]})
    if canonical_json_hash(frozen) != run.dataset_hash:
        return None
    samples = [Sample.model_validate(row) for row in frozen]
    _validate_families(samples)
    keys = {s.key for s in samples}
    if (
        len(keys) != len(rows)
        or families.keys() != keys
        or any(not s.family_id for s in samples)
        or [s.model_dump() for s in samples] != frozen
        or any(
            type(labels) is not dict
            or labels.keys() != keys
            or any(v not in ("PASS", "REJECT") for v in labels.values())
            for labels in reviews.values()
        )
    ):
        return None

    if not distinct_panel_examples(samples):
        return None
    plan, predictions = [], {}
    for sample in samples:
        if sample.split == "HOLDOUT":
            item = canonical_json_hash(sample.key)
            plan.append(
                {
                    "item_hash": item,
                    "family_hash": canonical_json_hash(sample.family_id),
                    "votes": [labels[sample.key] for labels in reviews.values()],
                }
            )
            predictions[item] = sample.prediction
    return (plan, predictions) if len(plan) >= 2 else None


def panel_diagnostics(run) -> dict | None:
    """Report initial votes only. Source describes declaration, not verified identity."""
    try:
        if (
            run.status not in ("CALIBRATED", "REJECTED")
            or run.method_version != METHOD
            or not run.report_hash
            or run.report_hash != report_hash(run)
        ):
            return None
        declared = any(
            field in run.review_set
            for field in ("assigned_panel", "ballot_receipts", "assigned_at")
        )
        if declared and not validate_assignment(run):
            return None
        inputs = _blind_inputs(run)
    except (
        AgentHubError,
        AttributeError,
        IndexError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        return None
    if inputs is None:
        return None
    stats = compare_reliability(*inputs)
    return {
        "source": "DECLARED_PANEL" if declared else "ACCOUNT_ONLY",
        **{key: stats[key] for key in _FIELDS},
        "delta_ci95": stats["bootstrap"]["intervals"]["model_minus_human"]["ci95"],
    }
