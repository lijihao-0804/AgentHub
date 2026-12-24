"""Opt-in, frozen family-level evidence policy for required judge projections."""

from fractions import Fraction
from typing import Any
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.admission import evaluate_admission
from packages.evaluation.calibration.assigned import validate_assignment
from packages.evaluation.calibration.metrics import agreement
from packages.evaluation.calibration.models import JudgeCalibrationRun as Run
from packages.evaluation.calibration.reviews import (
    Sample,
    _holdout_metrics,
    _pair_counts,
    _validate_families,
    conflicts,
    distinct_panel_examples,
    holdout,
)


def strict_policy(risk: str, *, mode: str = "strict-v1") -> dict[str, Any]:
    """Versioned presets. Changing these limits requires a new policy version."""
    if risk not in ("HIGH", "CRITICAL"):
        raise ValueError("Unknown semantic confidence risk")
    if mode not in ("strict-v1", "strict-v2"):
        raise ValueError("Unknown semantic confidence mode")
    return {
        "mode": mode,
        **({"min_holdout_reviewer_kappa": 0.6} if mode == "strict-v2" else {}),
        "risk": risk,
        "min_negative_families": 59 if risk == "HIGH" else 149,
        "max_family_upper_95": 0.05 if risk == "HIGH" else 0.02,
        "require_holdout_reference": True,
    }


def _sufficient_agreement(pair: dict, policy: dict) -> bool:
    """Compare κ at the exact decimal threshold, independent of display rounding."""
    matrix = pair["counts"]
    n = pair["paired"]
    same = sum(matrix[k][k] for k in matrix)
    chance = sum(sum(matrix[k].values()) * sum(row[k] for row in matrix.values()) for k in matrix)
    denominator = n * n - chance
    return denominator > 0 and Fraction(n * same - chance, denominator) >= Fraction(
        str(policy["min_holdout_reviewer_kappa"])
    )


def review_advisory(overlap: dict, metrics: dict) -> str:
    """A warning for the manager view, never a grant of REQUIRED status."""
    rows = overlap["HOLDOUT"]
    blind = rows["reviewer_a_vs_b"]
    if not rows["total"] or blind["unpaired"] or rows["model_vs_gold"]["unpaired"]:
        return "MISSING_PAIRS"
    preset = strict_policy("HIGH", mode="strict-v2")
    if not _sufficient_agreement(blind, preset):
        return "LOW_AGREEMENT"
    evidence = metrics.get("family_error_pass_diagnostics") or {}
    if (
        evidence.get("reject_count", 0) < preset["min_negative_families"]
        or evidence.get("upper_95") is None
        or evidence["upper_95"] > preset["max_family_upper_95"]
    ):
        return "LOW_SUPPORT"
    return "REVIEW_ONLY"


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise AgentHubError(
            "EVALUATION_CALIBRATION_INSUFFICIENT",
            f"Required judge evidence failed strict admission: {reason}.",
            409,
        )


def require_confidence(run: Run, policy: dict[str, Any]) -> None:
    """Never accept client diagnostics, or a rehashed report inconsistent with its rows."""
    try:
        _verify(run, policy)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise AgentHubError(
            "EVALUATION_CALIBRATION_INSUFFICIENT",
            "Malformed strict judge evidence.",
            409,
        ) from None


def _verify(run: Run, policy: dict[str, Any]) -> None:
    _require(
        policy == strict_policy(policy["risk"], mode=policy["mode"]), "unknown evidence policy"
    )
    data = run.review_set
    if {"assigned_panel", "ballot_receipts", "assigned_at"}.intersection(data):
        _require(
            policy["mode"] == "strict-v2" and validate_assignment(run),
            "unverified panel, ballot or reviewer agreement policy",
        )
    _require(
        isinstance(run.judge_config, dict)
        and isinstance(data["rubric"], dict)
        and {"name", "version", "dimensions"} <= data["rubric"].keys(),
        "missing judge or rubric",
    )
    families = data.get("families")
    rows = data["samples"]
    _require(isinstance(families, dict) and 2 <= len(rows) <= 500, "missing family coverage")
    samples = [Sample(**row, family_id=families[row["key"]]) for row in rows]
    _validate_families(samples)
    keys = {s.key for s in samples}
    _require(
        len(keys) == len(samples)
        and set(families) == keys
        and all(s.family_id and s.family_id == families[s.key] for s in samples)
        and canonical_json_hash([s.model_dump() for s in samples]) == run.dataset_hash,
        "dataset or family mismatch",
    )
    _require(distinct_panel_examples(samples), "duplicate or split prompt")
    for sample in samples:
        if sample.split == "HOLDOUT":
            _require(bool(sample.reference), "missing holdout reference")

    reviews = data["reviews"]
    first, second = reviews.values()
    actors = {UUID(actor) for actor in reviews}
    creator, resolver = UUID(data["creator"]), UUID(data["adjudicator"])
    resolutions = data["resolutions"]
    _require(
        len(actors) == 2
        and creator not in actors
        and resolver not in actors
        and (not resolutions or resolver != creator)
        and set(first) == set(second) == keys
        and set(resolutions) == set(conflicts(data))
        and all(
            label in ("PASS", "REJECT")
            for labels in (first, second, resolutions)
            for label in labels.values()
        )
        and data["gold"] == {**first, **resolutions}
        and run.human_labels_version == canonical_json_hash(data["gold"]),
        "incomplete or inconsistent blind adjudication",
    )
    gold = holdout(data)
    _require(set(gold.values()) == {"PASS", "REJECT"}, "missing holdout class")
    if policy["mode"] == "strict-v2":
        pair = _pair_counts([(first[k], second[k]) for k in gold])
        _require(
            _sufficient_agreement(pair, policy),
            "insufficient independent holdout reviewer agreement",
        )
    predictions = {s.key: s.prediction for s in samples if s.split == "HOLDOUT"}
    metrics = _holdout_metrics(gold, predictions, families)
    # Drift rows contain only prediction hashes. A changed batch needs a fresh
    # blind report, since its family outcomes cannot be independently rebuilt.
    if run.drift_checks:
        latest = run.drift_checks[-1]
        _require(
            latest["prediction_hash"] == canonical_json_hash(predictions)
            and canonical_json_hash(latest["metrics"]) == canonical_json_hash(metrics),
            "unverifiable drift batch",
        )
    metrics["reviewer_agreement"] = agreement(list(first.values()), [second[k] for k in first])
    metrics["admission"] = evaluate_admission(metrics)
    _require(
        canonical_json_hash(metrics) == canonical_json_hash(run.metrics)
        and metrics["admission"]["status"] == "CALIBRATED",
        "inconsistent measured results",
    )
    diagnostic = metrics["family_error_pass_diagnostics"]
    _require(
        diagnostic["reject_count"] >= policy["min_negative_families"],
        "insufficient independent negative families",
    )
    _require(
        diagnostic["upper_95"] <= policy["max_family_upper_95"],
        "family false-accept upper bound exceeded",
    )
