"""Periodic, opt-in rechecks. Beat supplies no credentials, labels or model choices."""

import logging
import os
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_gateway_options
from packages.core.config.settings import get_settings
from packages.core.workspace_rls import verified_workspace_scope
from packages.evaluation.calibration.prediction import (
    prediction_request,
    resolve_prediction,
    unavailable,
)
from packages.evaluation.calibration.reviews import Labels, ReviewService, report_hash
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import SessionScopedModelGenerator, SqlAlchemyModelGateway
from packages.observability import ProductionTraceSink

logger = logging.getLogger(__name__)
ENV = "AGENTHUB_JUDGE_DRIFT_BINDINGS"


class DriftBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    workspace_id: UUID
    run_id: UUID
    actor_id: UUID
    report_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    max_samples: int = Field(strict=True, ge=2, le=500)


def bindings() -> list[DriftBinding]:
    try:
        values = TypeAdapter(list[DriftBinding]).validate_json(os.environ.get(ENV, "[]"))
    except ValidationError:
        raise unavailable() from None
    if len({b.run_id for b in values}) != len(values):
        raise unavailable()
    return values


def _verify(run, binding):
    if (
        run.workspace_id != binding.workspace_id
        or run.id != binding.run_id
        or run.report_hash != binding.report_hash
        or report_hash(run) != binding.report_hash
        or not run.judge_config.get("execution_hash")
        or not run.judge_config.get("model_profile_id")
    ):
        raise unavailable()


async def _resolve(session, binding, config):
    context, plan, digest = await resolve_prediction(
        session, binding.workspace_id, binding.actor_id, config
    )
    if digest != config["execution_hash"]:
        raise unavailable()
    return context, plan


def _gateway(session):
    return SqlAlchemyModelGateway(
        session,
        credential_cipher=ProviderCredentialCipher.from_settings(get_settings()),
        **worker_gateway_options(get_settings()),
        trace_sink=ProductionTraceSink(),
    )


async def recheck(factory, binding: DriftBinding) -> str:
    """Commit the dispatch fence before generation. Ambiguous attempts need human review."""
    async with factory.begin() as session:
        service = ReviewService(session, binding.workspace_id)
        run = await service.get(binding.run_id, lock=True)
        deadline = run.next_check_at
        if run.status != "CALIBRATED" or not deadline or deadline > datetime.now(UTC):
            return "SKIPPED"
        _verify(run, binding)
        due = deadline.astimezone(UTC).isoformat()
        if any(check.get("deadline") == due for check in run.drift_checks or []):
            return "NEEDS_ATTENTION"
        config = run.judge_config
        _, plan = await _resolve(session, binding, config)
        holdout = [s for s in run.review_set["samples"] if s["split"] == "HOLDOUT"]
        if not 2 <= len(holdout) <= binding.max_samples:
            raise unavailable()
        requests = [
            (item["key"], prediction_request(plan, config, run.review_set["rubric"], item))
            for item in holdout
        ]
        attempt = {
            "id": str(uuid4()),
            "deadline": due,
            "at": datetime.now(UTC).isoformat(),
            "actor": str(binding.actor_id),
            "execution_hash": config["execution_hash"],
            "report_hash": binding.report_hash,
            "status": "DISPATCH_RESERVED",
        }
        run.drift_checks = [*(run.drift_checks or []), attempt]

    generator = SessionScopedModelGenerator(factory, _gateway)
    labels = {}
    try:
        for key, request in requests:
            async with factory() as session:
                context, current = await _resolve(session, binding, config)
            if current != plan:
                raise unavailable()
            response = await generator.generate_resolved(context, plan, request)
            if (
                response.provider != plan.primary.provider
                or response.model != plan.primary.model
                or response.tool_calls
                or response.finish_reason not in (None, "stop")
                or response.content.strip() not in ("PASS", "REJECT")
            ):
                raise unavailable()
            labels[key] = response.content.strip()
        payload = Labels(labels=labels)
    except Exception:
        payload = None

    async with factory.begin() as session:
        service = ReviewService(session, binding.workspace_id)
        run = await service.get(binding.run_id, lock=True)
        _verify(run, binding)
        if (
            run.status != "CALIBRATED"
            or run.next_check_at != deadline
            or not run.drift_checks
            or run.drift_checks[-1] != attempt
        ):
            return "STALE"
        if payload is None:
            run.drift_checks = [*run.drift_checks[:-1], {**attempt, "status": "UNKNOWN_OUTCOME"}]
            return "NEEDS_ATTENTION"
        await _resolve(session, binding, config)
        await service.record_drift(run, binding.actor_id, payload)
        run.drift_checks = [
            *run.drift_checks[:-2],
            {**attempt, **run.drift_checks[-1], "status": run.status},
        ]
        return run.status


async def run_checks(
    factory,
    authorized: Sequence[DriftBinding],
    *,
    verified_workspaces: frozenset[UUID] | None = None,
) -> None:
    if verified_workspaces is not None and verified_workspaces != {
        binding.workspace_id for binding in authorized
    }:
        raise RuntimeError("Unverified worker job ownership")
    failed = 0
    for binding in authorized:
        try:
            # Scope every session, including the dispatch fence, gateway and
            # final result. Exit before advancing to another binding.
            with (
                verified_workspace_scope(binding.workspace_id)
                if verified_workspaces is not None
                else nullcontext()
            ):
                result = await recheck(factory, binding)
            if result not in ("NEEDS_ATTENTION", "STALE"):
                if result == "REJECTED":
                    logger.warning("Judge drift rejected calibration %s", binding.run_id)
                continue
        except Exception:
            # Provider exceptions can include request text. Never send them to Celery.
            pass
        failed += 1
        logger.warning("Judge drift check requires attention for %s", binding.run_id)
    if failed:
        raise RuntimeError(f"{failed} calibration drift checks require attention")


@dataclass(frozen=True, slots=True)
class DriftBatch:
    """Freeze the server policy once for both worker verification and execution."""

    authorized: tuple[DriftBinding, ...] = field(
        init=False, default_factory=lambda: tuple(bindings()), repr=False
    )

    async def __call__(self, factory, *, verified_workspaces: frozenset[UUID] | None = None):
        await run_checks(factory, self.authorized, verified_workspaces=verified_workspaces)


@celery_app.task(name="agenthub.monitor_judge_drift", ignore_result=True)
def monitor_judge_drift() -> None:
    batch = DriftBatch()
    if batch.authorized:
        run_in_worker_runtime(batch)
