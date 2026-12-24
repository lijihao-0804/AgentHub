"""Blind binary gold sets. Each mutation serializes on the workspace-scoped run."""

import re
import secrets
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.admission import DEFAULT_THRESHOLDS, evaluate_admission
from packages.evaluation.calibration.assigned import AssignedPanel, assignment_fields
from packages.evaluation.calibration.metrics import (
    agreement,
    cohen_kappa,
    error_pass_diagnostics,
    error_pass_rate,
    macro_f1,
)
from packages.evaluation.calibration.models import JudgeCalibrationRun as Run
from packages.evaluation.calibration.models import RubricVersion
from packages.evaluation.calibration.prediction_origin import PredictionOrigin, valid_import
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.scoring.models import EvaluationProfile

Label = Literal["PASS", "REJECT"]
Key = Annotated[str, Field(min_length=1, max_length=128)]
METHOD = "blind-binary-v2"
INTERVAL = timedelta(days=30)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Sample(Input):
    key: Key
    split: Literal["DEV", "HOLDOUT"]
    prompt: str = Field(min_length=1, max_length=8192)
    answer: str = Field(min_length=1, max_length=8192)
    reference: str | None = Field(default=None, min_length=1, max_length=8192)
    prediction: Label
    family_id: Key | None = None

    @field_validator("family_id", mode="before")
    @classmethod
    def normalize_family(cls, value: Any) -> Any:
        return normalized_identity(value) if isinstance(value, str) else value

    @model_serializer(mode="wrap")
    def serialize_sample(self, handler) -> dict:
        item = handler(self)
        if self.family_id is None:
            # Historical hashes include reference=null but no family field.
            item.pop("family_id", None)
        return item


class CalibrationSet(Input):
    opaque_keys: bool = Field(default=False, strict=True)
    assigned_panel: AssignedPanel | None = None
    prediction_origin: PredictionOrigin | None = None
    profile_id: UUID
    model_profile_id: UUID | None = None
    scorer_id: Key
    rubric_version_id: UUID
    model: Key
    prompt_version: Key
    language: Key
    samples: list[Sample] = Field(min_length=2, max_length=500)


class Labels(Input):
    labels: dict[Key, Label] = Field(max_length=500)

    @field_validator("labels", mode="before")
    @classmethod
    def distinct_keys(cls, value: Any) -> Any:
        if isinstance(value, dict) and len({str(k).strip() for k in value}) != len(value):
            raise ValueError("Duplicate label key after trimming.")
        return value


def invalid(message: str) -> AgentHubError:
    return AgentHubError("EVALUATION_CALIBRATION_INVALID", message, 422)


def conflict(message: str) -> AgentHubError:
    return AgentHubError("EVALUATION_CALIBRATION_CONFLICT", message, 409)


def _appointment(panel: AssignedPanel, actor: UUID) -> dict:
    try:
        return assignment_fields(panel, actor)
    except ValueError:
        raise invalid("Invalid, expired or creator-held panel appointment.") from None


def _validate_families(samples: list[Sample]) -> None:
    require_ids = any(s.family_id is not None for s in samples)
    families: dict[str, str] = {}
    prompts: dict[str, str] = {}
    for sample in samples:
        if require_ids and sample.family_id is None:
            raise invalid("Provide family_id for every sample or none.")
        if (
            sample.family_id is not None
            and families.setdefault(sample.family_id, sample.split) != sample.split
        ):
            raise invalid("A family cannot span DEV and HOLDOUT.")
        if prompts.setdefault(normalized_identity(sample.prompt), sample.split) != sample.split:
            raise invalid("A normalized prompt cannot span DEV and HOLDOUT.")


def distinct_panel_examples(samples: list[Sample]) -> bool:
    """Use one prompt population for intake, blind reporting and strict admission."""
    prompts: dict[str, str | None] = {}
    pairs: set[tuple[str, str]] = set()
    for sample in samples:
        prompt = normalized_identity(sample.prompt)
        pair = (prompt, normalized_identity(sample.answer))
        if prompts.setdefault(prompt, sample.family_id) != sample.family_id or pair in pairs:
            return False
        pairs.add(pair)
    return True


def measure(gold: dict, predictions: dict) -> dict:
    truth = list(gold.values())
    predicted = [predictions[k] for k in gold]
    return {
        "count": len(gold),
        "accuracy": agreement(truth, predicted),
        "cohen_kappa": cohen_kappa(truth, predicted),
        "macro_f1": macro_f1(truth, predicted),
        "error_pass_rate": error_pass_rate(truth, predicted),
        "error_pass_diagnostics": error_pass_diagnostics(
            truth, predicted, limit=DEFAULT_THRESHOLDS["max_error_pass_rate"]
        ),
    }


def report_hash(run: Run) -> str:
    return canonical_json_hash(
        {
            "workspace": str(run.workspace_id),
            "run": str(run.id),
            "rubric": str(run.rubric_version_id),
            "judge": run.judge_config,
            "dataset": run.dataset_hash,
            "labels": run.human_labels_version,
            "method": run.method_version,
            "reviews": run.review_set,
            "metrics": run.metrics,
        }
    )


def conflicts(data: dict) -> list[str]:
    if len(data["reviews"]) != 2:
        return []
    a, b = data["reviews"].values()
    return sorted(k for k in a if a[k] != b[k])


def holdout(data: dict) -> dict:
    return {s["key"]: data["gold"][s["key"]] for s in data["samples"] if s["split"] == "HOLDOUT"}


def _holdout_metrics(gold: dict, predictions: dict, families: dict | None) -> dict:
    if any(
        gold[k] not in ("PASS", "REJECT") or predictions.get(k) not in ("PASS", "REJECT")
        for k in gold
    ):
        raise invalid("Complete binary holdout labels and predictions are required.")
    metrics = measure(gold, predictions)
    if families is None:
        return metrics

    # One trial per family with a human rejection. Any false accept wins within it.
    outcomes: dict[str, str] = {}
    for key, label in gold.items():
        family = families.get(key)
        if not family:
            raise invalid("Incomplete holdout family mapping.")
        if label == "REJECT":
            outcomes.setdefault(family, "REJECT")
            if predictions[key] == "PASS":
                outcomes[family] = "PASS"
    truth = ["REJECT"] * len(outcomes)
    predicted = list(outcomes.values())
    metrics["family_error_pass_diagnostics"] = {
        **error_pass_diagnostics(truth, predicted, limit=DEFAULT_THRESHOLDS["max_error_pass_rate"]),
        "error_pass_rate": error_pass_rate(truth, predicted),
    }
    return metrics


def _pair_counts(pairs: list[tuple]) -> dict:
    """Rows are the left vote, columns the right. Only paired binary votes enter κ."""
    labels = ("PASS", "REJECT")
    counts = {a: dict.fromkeys(labels, 0) for a in labels}
    left, right = [], []
    missing_left = missing_right = 0
    for a, b in pairs:
        missing_left += a not in labels
        missing_right += b not in labels
        if a in labels and b in labels:
            counts[a][b] += 1
            left.append(a)
            right.append(b)
    return {
        "total": len(pairs),
        "paired": len(left),
        "unpaired": len(pairs) - len(left),
        "missing_left": missing_left,
        "missing_right": missing_right,
        "coverage": len(left) / len(pairs) if pairs else None,
        "counts": counts,
        "agreement": agreement(left, right),
        "cohen_kappa": cohen_kappa(left, right),
    }


def _overlap_slice(rows: list[tuple]) -> dict:
    disputes = [
        (a, b, model, gold)
        for a, b, model, gold in rows
        if a in ("PASS", "REJECT") and b in ("PASS", "REJECT") and a != b
    ]
    predictions = [model for _, _, model, _ in disputes if model in ("PASS", "REJECT")]
    passes = predictions.count("PASS")
    return {
        "total": len(rows),
        "reviewer_a_vs_b": _pair_counts([(a, b) for a, b, _, _ in rows]),
        "model_vs_gold": _pair_counts([(model, gold) for _, _, model, gold in rows]),
        "disputed": {
            "total": len(disputes),
            "model_votes": len(predictions),
            "missing_model": len(disputes) - len(predictions),
            "model_pass": passes,
            "model_reject": len(predictions) - passes,
            "model_pass_rate": passes / len(predictions) if predictions else None,
            "matches_a": sum(model == a for a, _, model, _ in disputes),
            "matches_b": sum(model == b for _, b, model, _ in disputes),
            "model_vs_gold": _pair_counts([(model, gold) for _, _, model, gold in disputes]),
        },
    }


def review_overlap(run: Run) -> dict | None:
    """Aggregate original blind votes and frozen predictions only after adjudication.

    A/B are stable anonymous slots within this run, not submission order. Missing
    or nonbinary votes reduce coverage only for the comparisons requiring them.
    Gold is read as stored, never inferred from one reviewer or a drift check.
    """
    if not run.report_hash or run.status not in ("CALIBRATED", "REJECTED"):
        return None
    data = run.review_set
    samples, reviews, gold = data["samples"], data["reviews"], data.get("gold", {})
    if len(reviews) > 2 or not isinstance(gold, dict):
        return None
    votes = [reviews[k] for k in sorted(reviews)]
    if any(not isinstance(v, dict) for v in votes):
        return None
    first = votes[0] if votes else {}
    second = votes[1] if len(votes) == 2 else {}
    slices = {"ALL": [], "DEV": [], "HOLDOUT": []}
    seen = set()
    for sample in samples:
        key, split = sample["key"], sample["split"]
        if key in seen or split not in ("DEV", "HOLDOUT"):
            return None
        seen.add(key)
        row = (first.get(key), second.get(key), sample.get("prediction"), gold.get(key))
        slices["ALL"].append(row)
        slices[split].append(row)
    return {name: _overlap_slice(rows) for name, rows in slices.items()}


def summary(run: Run) -> dict[str, Any]:
    overlap = (
        review_overlap(run) if run.report_hash and report_hash(run) == run.report_hash else None
    )
    return {
        **({"review_overlap": overlap} if overlap is not None else {}),
        "id": run.id,
        "status": run.status,
        "report_hash": run.report_hash,
        "dataset_hash": run.dataset_hash,
        "metrics": run.metrics,
        "next_check_at": run.next_check_at,
        "review_count": len(run.review_set["reviews"]),
        "drift": (
            {k: v for k, v in run.drift_checks[-1].items() if k != "actor"}
            if run.drift_checks
            else None
        ),
    }


class ReviewService:
    def __init__(self, session: AsyncSession, workspace_id: UUID):
        self.session = session
        self.workspace = workspace_id

    async def create(self, actor: UUID, payload: CalibrationSet) -> Run:
        run = await self._prepare(actor, payload, lock=True)
        self.session.add(run)
        await self.session.flush()
        return run

    async def preview(self, actor: UUID, payload: CalibrationSet) -> dict:
        """Validate the exact creation path without persisting samples or decisions."""
        from packages.evaluation.calibration.confidence import strict_policy

        if payload.assigned_panel is None:
            raise invalid("Preview requires an assigned panel.")
        run = await self._prepare(actor, payload)
        data = run.review_set
        keys = [s["key"] for s in data["samples"] if s["split"] == "HOLDOUT"]
        if run.judge_config.get("execution_hash"):
            route = "BOUND_WORKER"
        elif "prediction_origin" in data:
            route = "SIGNED_OFFLINE_V2"
        elif re.fullmatch(r"answer-quality-v2:[0-9a-f]{64}", payload.prompt_version):
            route = "OFFLINE_V2_FORMAT"
        else:
            route = "OTHER_FORMAT"
        return {
            "sample_count": len(data["samples"]),
            "holdout_count": len(keys),
            "holdout_families": len({data["families"][key] for key in keys}),
            "expires_at": data["assigned_panel"]["expires_at"],
            "route": route,
            "minimum_negative_families": {
                risk: strict_policy(risk, mode="strict-v2")["min_negative_families"]
                for risk in ("HIGH", "CRITICAL")
            },
        }

    async def _prepare(self, actor: UUID, payload: CalibrationSet, *, lock: bool = False) -> Run:
        if payload.assigned_panel is not None and (
            not payload.opaque_keys
            or any(not s.reference or not s.family_id for s in payload.samples)
        ):
            raise invalid("Assigned batches require opaque keys, families and references.")
        rubric = await self.session.scalar(
            select(RubricVersion).where(
                RubricVersion.workspace_id == self.workspace,
                RubricVersion.id == payload.rubric_version_id,
            )
        )
        profile = await self.session.scalar(
            select(EvaluationProfile).where(
                EvaluationProfile.workspace_id == self.workspace,
                EvaluationProfile.id == payload.profile_id,
            )
        )
        if rubric is None or profile is None:
            raise AgentHubError(
                "EVALUATION_CALIBRATION_TARGET_NOT_FOUND", "Rubric or profile not found.", 404
            )
        samples = sorted(payload.samples, key=lambda s: s.key)
        _validate_families(samples)
        if payload.assigned_panel is not None and not distinct_panel_examples(samples):
            raise invalid("Use one family per prompt and unique answers within each prompt.")
        if payload.opaque_keys and any(s.family_id is None for s in samples):
            raise invalid("Blind expert batches require source families.")
        if len({s.key for s in samples}) != len(samples) or len(
            {(s.prompt, s.answer) for s in samples}
        ) != len(samples):
            raise invalid("Duplicate key or prompt/answer pair.")
        if sum(s.split == "HOLDOUT" for s in samples) < 2:
            raise invalid("At least two holdout samples are required.")
        if rubric.reference_required and any(not s.reference for s in samples):
            raise invalid("This rubric requires references.")
        if payload.opaque_keys:
            # Discard source identifiers and order even for old detail clients.
            samples = sorted(
                (s.model_copy(update={"key": secrets.token_hex(16)}) for s in samples),
                key=lambda s: s.key,
            )
        items = [s.model_dump() for s in samples]
        dataset_hash = canonical_json_hash(items)
        data = {
            "creator": str(actor),
            "samples": items,
            "reviews": {},
            "rubric": {
                "name": rubric.name,
                "version": rubric.version,
                "dimensions": rubric.dimensions,
                "anchors": rubric.anchors,
                "reference_required": rubric.reference_required,
            },
        }
        # Blind detail and prediction consumers project directly from samples.
        if "family_id" in items[0]:
            data["families"] = {item["key"]: item.pop("family_id") for item in items}
        config = payload.model_dump(
            mode="json",
            exclude={
                "samples",
                "rubric_version_id",
                "opaque_keys",
                "assigned_panel",
                "prediction_origin",
            },
            exclude_none=True,
        )
        config.update(domain=profile.domain, scorer_version="v1")
        if payload.prediction_origin is not None:
            if not valid_import(self.workspace, actor, payload, data["rubric"]):
                raise invalid("The appointed prediction origin could not be verified.")
            data["prediction_origin"] = payload.prediction_origin.model_dump(mode="json")
        if payload.model_profile_id:
            from packages.evaluation.calibration.prediction import resolve_prediction

            _, _, config["execution_hash"] = await resolve_prediction(
                self.session, self.workspace, actor, config
            )
        if payload.assigned_panel is not None:
            appointment = _appointment(payload.assigned_panel, actor)
            if re.fullmatch(r"answer-quality-v2:[0-9a-f]{64}", payload.prompt_version):
                from packages.evaluation.calibration.population import check_population

                await check_population(self.session, self.workspace, payload, lock=lock)
                # Lock contention or the scan may have outlived the appointment.
                appointment = _appointment(payload.assigned_panel, actor)
            data.update(appointment)
        return Run(
            workspace_id=self.workspace,
            rubric_version_id=rubric.id,
            judge_config=config,
            status="LABELING",
            method_version=METHOD,
            dataset_hash=dataset_hash,
            review_set=data,
            drift_checks=[],
        )

    async def get(self, run_id: UUID, *, lock: bool = False) -> Run:
        query = select(Run).where(
            Run.workspace_id == self.workspace, Run.id == run_id, Run.method_version == METHOD
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        run = await self.session.scalar(query)
        if not run or not run.review_set:
            raise AgentHubError(
                "EVALUATION_CALIBRATION_NOT_FOUND", "Calibration set not found.", 404
            )
        return run

    async def review(self, run_id: UUID, actor: UUID, payload: Labels) -> Run:
        run = await self.get(run_id, lock=True)
        if "assigned_panel" in run.review_set:
            raise conflict("Assigned batches require a blind ballot.")
        return await self._review_locked(run, actor, payload, run.review_set)

    async def _review_locked(self, run: Run, actor: UUID, payload: Labels, data: dict) -> Run:
        reviews = data["reviews"]
        if (
            run.status != "LABELING"
            or len(reviews) >= 2
            or str(actor) in reviews
            or str(actor) == data["creator"]
        ):
            raise conflict(
                "Two independent reviewers other than the prediction submitter are required."
            )
        if set(payload.labels) != {s["key"] for s in data["samples"]}:
            raise invalid("Label every sample exactly once.")
        run.review_set = {**data, "reviews": {**reviews, str(actor): payload.labels}}
        await self.session.flush()
        return run

    async def adjudicate(self, run_id: UUID, actor: UUID, payload: Labels) -> Run:
        run = await self.get(run_id, lock=True)
        if "assigned_panel" in run.review_set:
            raise conflict("Assigned batches require a blind ballot.")
        return await self._adjudicate_locked(run, actor, payload, run.review_set)

    async def _adjudicate_locked(self, run: Run, actor: UUID, payload: Labels, data: dict) -> Run:
        reviews = data["reviews"]
        if (
            run.status != "LABELING"
            or len(reviews) != 2
            or str(actor) in reviews
            or (conflicts(data) and str(actor) == data["creator"])
        ):
            raise conflict("Adjudication requires two reviews and an independent adjudicator.")
        if set(payload.labels) != set(conflicts(data)):
            raise invalid("Resolve exactly the disputed samples.")
        first, second = reviews.values()
        gold = {**first, **payload.labels}
        resolved = {
            **data,
            "adjudicator": str(actor),
            "resolutions": payload.labels,
            "gold": gold,
        }
        predictions = {s["key"]: s["prediction"] for s in data["samples"]}
        metrics = _holdout_metrics(holdout(resolved), predictions, data.get("families"))
        metrics["reviewer_agreement"] = agreement(list(first.values()), [second[k] for k in first])
        verdict = evaluate_admission(metrics)
        run.review_set = resolved
        run.human_labels_version = canonical_json_hash(gold)
        run.metrics = {**metrics, "admission": verdict}
        run.status = verdict["status"]
        run.report_hash = report_hash(run)
        if run.status == "CALIBRATED":
            run.activated_at = datetime.now(UTC)
            run.next_check_at = run.activated_at + INTERVAL
        await self.session.flush()
        return run

    async def monitor_due(
        self,
        run_id: UUID,
        actor: UUID,
        predict: Callable[[dict, dict, list[dict]], Awaitable[dict[str, Label]]],
    ) -> Run | None:
        """Process one scheduled check with an injected read-only prediction source.

        Callers own the transaction. No row lock is held during prediction. Concurrent
        results for an already consumed deadline are discarded.
        """
        run = await self.get(run_id)
        deadline = run.next_check_at
        if run.status != "CALIBRATED" or not deadline or deadline > datetime.now(UTC):
            return None
        if "assigned_panel" in run.review_set and not run.judge_config.get("execution_hash"):
            raise conflict("Start a new appointed calibration when the baseline expires.")
        if run.judge_config.get("execution_hash"):
            raise conflict("Bound calibrations require the authorized drift worker.")
        if report_hash(run) != run.report_hash:
            raise conflict("Invalid calibration baseline.")
        items = [
            {k: v for k, v in s.items() if k not in ("prediction", "split")}
            for s in run.review_set["samples"]
            if s["split"] == "HOLDOUT"
        ]
        labels = Labels(
            labels=await predict(
                deepcopy(run.judge_config), deepcopy(run.review_set["rubric"]), items
            )
        )
        current = await self.get(run_id, lock=True)
        if current.next_check_at != deadline or current.status != "CALIBRATED":
            return None
        return await self.check_drift(run_id, actor, labels)

    async def check_drift(self, run_id: UUID, actor: UUID, payload: Labels) -> Run:
        run = await self.get(run_id, lock=True)
        if run.judge_config.get("execution_hash"):
            raise conflict("Bound calibrations require the authorized drift worker.")
        if "assigned_panel" in run.review_set:
            raise conflict("Start a new appointed calibration when the baseline expires.")
        return await self.record_drift(run, actor, payload)

    async def record_drift(self, run: Run, actor: UUID, payload: Labels) -> Run:
        """Apply a validated prediction batch while holding the run lock."""
        if run.workspace_id != self.workspace:
            raise conflict("Invalid calibration workspace.")
        if run.status != "CALIBRATED" or run.report_hash != report_hash(run):
            raise conflict("A valid calibrated baseline is required.")
        gold = holdout(run.review_set)
        if set(payload.labels) != set(gold):
            raise invalid("Provide new judge predictions for exactly the holdout.")
        metrics = _holdout_metrics(gold, payload.labels, run.review_set.get("families"))
        verdict = evaluate_admission(metrics)
        now = datetime.now(UTC)
        check = {
            "at": now.isoformat(),
            "actor": str(actor),
            "metrics": metrics,
            "admission": verdict,
            "prediction_hash": canonical_json_hash(payload.labels),
            "accuracy_change": metrics["accuracy"] - run.metrics["accuracy"],
        }
        run.drift_checks = [*(run.drift_checks or []), check]
        if verdict["status"] != "CALIBRATED":
            run.status = "REJECTED"
            run.next_check_at = None
        else:
            run.next_check_at = now + INTERVAL
        await self.session.flush()
        return run


async def due_calibrations(session: AsyncSession, workspace_id: UUID) -> list[UUID]:
    """Periodic scheduler input. Overdue reports fail admission even without a scheduler."""
    return list(
        await session.scalars(
            select(Run.id)
            .where(
                Run.workspace_id == workspace_id,
                Run.method_version == METHOD,
                Run.status == "CALIBRATED",
                Run.next_check_at <= datetime.now(UTC),
            )
            .order_by(Run.next_check_at, Run.id)
        )
    )
