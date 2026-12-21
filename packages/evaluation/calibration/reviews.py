"""Blind binary gold sets. Each mutation serializes on the workspace-scoped run."""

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
from packages.evaluation.calibration.metrics import (
    agreement,
    cohen_kappa,
    error_pass_diagnostics,
    error_pass_rate,
    macro_f1,
)
from packages.evaluation.calibration.models import JudgeCalibrationRun as Run
from packages.evaluation.calibration.models import RubricVersion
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


def _validate_families(samples: list[Sample]) -> None:
    if all(s.family_id is None for s in samples):
        return
    families: dict[str, str] = {}
    prompts: dict[str, str] = {}
    for sample in samples:
        if sample.family_id is None:
            raise invalid("Provide family_id for every sample or none.")
        if families.setdefault(sample.family_id, sample.split) != sample.split:
            raise invalid("A family cannot span DEV and HOLDOUT.")
        if prompts.setdefault(normalized_identity(sample.prompt), sample.split) != sample.split:
            raise invalid("A normalized prompt cannot span DEV and HOLDOUT.")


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


def summary(run: Run) -> dict[str, Any]:
    return {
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
        if len({s.key for s in samples}) != len(samples) or len(
            {(s.prompt, s.answer) for s in samples}
        ) != len(samples):
            raise invalid("Duplicate key or prompt/answer pair.")
        if sum(s.split == "HOLDOUT" for s in samples) < 2:
            raise invalid("At least two holdout samples are required.")
        if rubric.reference_required and any(not s.reference for s in samples):
            raise invalid("This rubric requires references.")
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
            mode="json", exclude={"samples", "rubric_version_id"}, exclude_none=True
        )
        config.update(domain=profile.domain, scorer_version="v1")
        if payload.model_profile_id:
            from packages.evaluation.calibration.prediction import resolve_prediction

            _, _, config["execution_hash"] = await resolve_prediction(
                self.session, self.workspace, actor, config
            )
        run = Run(
            workspace_id=self.workspace,
            rubric_version_id=rubric.id,
            judge_config=config,
            status="LABELING",
            method_version=METHOD,
            dataset_hash=dataset_hash,
            review_set=data,
            drift_checks=[],
        )
        self.session.add(run)
        await self.session.flush()
        return run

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
        data = run.review_set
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
        data = run.review_set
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
