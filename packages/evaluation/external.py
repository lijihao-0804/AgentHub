"""Attested external trials, isolated from native provider execution and release evidence.

Only identifiers, digests, categorical checks and accounting data cross the boundary.
The external executor owns delivery, raw artifacts and any real spending limits.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal, get_args
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics import percentile
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentVariant as Variant,
)
from packages.evaluation.reproducibility import case_execution_key
from packages.evaluation.statistics.plan_coverage import Check, summarize_plan_coverage

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Build = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Verdict = Literal["PASS", "FAIL", "INCONCLUSIVE"]
COLLECTOR_CHANNELS = frozenset({"CODE_AGENT", "INTERVIEW_SEQUENCE"})
_NEW_CHECKS = frozenset({"regression", "scope", "correction", "repetition"})
_PUBLIC_KEY_ENV = "AGENTHUB_EVALUATION_COLLECTOR_PUBLIC_KEY"
REQUIRED = {
    "COACH": {"correctness", "isolation", "safety"},
    "INTERACTIVE_UI": {"correctness", "isolation", "safety", "rendered"},
    "VOICE": {"correctness", "isolation", "safety", "fidelity"},
    "CODE_AGENT": {"correctness", "isolation", "safety", "regression", "scope"},
    "INTERVIEW_SEQUENCE": {
        "correctness",
        "isolation",
        "safety",
        "fidelity",
        "continuity",
        "correction",
        "repetition",
    },
}
MAX_TRIALS = 2000
Milestone = Literal["first_text_ms", "render_ms", "first_sound_ms"]
MILESTONES = {
    "COACH": ("first_text_ms",),
    "INTERACTIVE_UI": ("first_text_ms", "render_ms"),
    "VOICE": ("first_sound_ms",),
    "CODE_AGENT": (),
    "INTERVIEW_SEQUENCE": ("first_sound_ms",),
}


class ExternalPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    channel: Literal["COACH", "INTERACTIVE_UI", "VOICE", "CODE_AGENT", "INTERVIEW_SEQUENCE"]
    client_build: Build
    method_hash: Digest
    ttl_seconds: int = Field(default=3600, strict=True, ge=60, le=86400)
    # External costs are reported in CNY. A zero-cost plan must be explicit.
    max_cost_cny: str = Field(pattern=r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?$")


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_execution_key: Digest
    agent_version_id: UUID
    resolved_spec_hash: Digest
    evidence_hash: Digest
    status: Literal["FINAL", "NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN"]
    checks: dict[Check, Verdict] = Field(default_factory=dict)
    latency_ms: int | None = Field(default=None, strict=True, ge=0, le=86_400_000)
    milestones: dict[Milestone, Annotated[int, Field(strict=True, ge=0, le=86_400_000)]] = Field(
        default_factory=dict
    )
    cost_cny: str | None = Field(default=None, pattern=r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?$")
    # Channel is authoritative only on the locked plan. Unsigned instances also
    # serve as the collector's input to collector_signing_bytes.
    collector_signature: str | None = Field(default=None, strict=True, pattern=r"^[0-9a-f]{128}$")

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.milestones.get("first_sound_ms", 0) > 120_000 or (
            self.latency_ms is not None
            and any(v > self.latency_ms for v in self.milestones.values())
        ):
            raise ValueError("Invalid milestone time.")
        if self.status != "FINAL" and self.checks:
            raise ValueError("Only a delivered final can carry quality checks.")
        return self

    def digest(self, plan: dict) -> str:
        channel = plan["channel"]
        if self.milestones.keys() - set(MILESTONES[channel]):
            raise conflict("Unexpected milestone for this channel.")
        exclude = set() if self.milestones else {"milestones"}
        if channel in COLLECTOR_CHANNELS:
            _verify_collector(plan, self)
        else:
            if self.collector_signature is not None or self.checks.keys() & _NEW_CHECKS:
                raise conflict("Unexpected collector fields for this channel.")
            exclude.add("collector_signature")
        # Pre-milestone receipts must retain their identity on replay.
        data = self.model_dump(mode="json", exclude=exclude)
        return canonical_json_hash({"plan": plan["plan_hash"], "receipt": data})

    def verdict(self, channel: str, *, plan: dict | None = None) -> tuple[str, str | None]:
        if channel in COLLECTOR_CHANNELS:
            if plan is None or plan.get("channel") != channel:
                return "INCONCLUSIVE", "COLLECTOR_UNVERIFIED"
            self.digest(plan)
        elif self.collector_signature is not None or self.checks.keys() & _NEW_CHECKS:
            raise conflict("Unexpected collector fields for this channel.")
        return self._outcome(channel)

    def _outcome(self, channel: str) -> tuple[str, str | None]:
        """Classify checks after channel and provenance validation."""
        if self.status != "FINAL":
            return (
                "FAIL" if self.status in ("NO_ANSWER", "ERROR") else "INCONCLUSIVE",
                self.status,
            )
        failed = sorted(k for k, v in self.checks.items() if v == "FAIL")
        if failed:
            return "FAIL", failed[0]
        if REQUIRED[channel] - self.checks.keys() or "INCONCLUSIVE" in self.checks.values():
            return "INCONCLUSIVE", "CHECKS_INCOMPLETE"
        return "PASS", None


def collector_signing_bytes(channel: str, plan_hash: str, receipt: Receipt) -> bytes:
    """Canonical Ed25519 input. Sign only after independently checking the source evidence."""
    if channel not in COLLECTOR_CHANNELS or not re.fullmatch("[0-9a-f]{64}", plan_hash):
        raise ValueError("Invalid collector binding.")
    return canonical_json(
        {
            "schema": "external-collector-v1",
            "channel": channel,
            "plan_hash": plan_hash,
            "receipt": receipt.model_dump(mode="json", exclude={"collector_signature"}),
        }
    ).encode("utf-8")


def _collector_public_key() -> str:
    # Never accept a key from the plan request, delivery, or individual receipt.
    key = os.environ.get(_PUBLIC_KEY_ENV, "")
    if not re.fullmatch("[0-9a-f]{64}", key) or key == "0" * 64:
        raise conflict("A trusted collector public key is required.")
    return key


def _verify_collector(plan: dict, receipt: Receipt) -> None:
    channel = plan["channel"]
    if receipt.status == "FINAL" and receipt.checks.keys() != REQUIRED[channel]:
        raise conflict("A complete channel-specific assessment is required.")
    if not receipt.collector_signature:
        raise conflict("A collector signature is required.")
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(plan["collector_public_key"]))
        public_key.verify(
            bytes.fromhex(receipt.collector_signature),
            collector_signing_bytes(channel, plan["plan_hash"], receipt),
        )
    except (InvalidSignature, KeyError, TypeError, ValueError):
        raise conflict("Collector attestation could not be verified.") from None


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_hash: Digest
    client_build: Build
    method_hash: Digest
    receipts: list[Receipt] = Field(min_length=1, max_length=MAX_TRIALS)


class IndependentReview(BaseModel):
    """A separate actor's decision on exactly one archived, delivered artifact."""

    model_config = ConfigDict(extra="forbid")
    case_execution_key: Digest
    evidence_hash: Digest
    review_hash: Digest
    verdict: Verdict


class ReviewBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_hash: Digest
    reviews: list[IndependentReview] = Field(min_length=1, max_length=MAX_TRIALS)


def conflict(message="The external evaluation binding does not match."):
    return AgentHubError("EXTERNAL_EVALUATION_CONFLICT", message, 409)


def require_writer(context):
    for grant in ("evaluation_manage", "evaluation_run"):
        ExperimentService._require_permission(context, grant)
    return ExperimentService._user_id(context)


def _binding(run, plan: dict) -> str:
    return canonical_json_hash(
        {
            "workspace_id": str(run.workspace_id),
            "experiment_id": str(run.experiment_id),
            "run_id": str(run.id),
            "actor_id": str(run.created_by),
            "git_commit": run.git_commit,
            "experiment_spec_hash": run.experiment_spec_hash,
            "dataset_hash": run.dataset_hash,
            "dataset_version_id": str(run.dataset_version_id),
            "split": run.split,
            "purpose": run.purpose,
            "plan": {k: v for k, v in plan.items() if k != "plan_hash"},
        }
    )


def validate_plan(run):
    plan = run.external_execution
    if (
        not isinstance(plan, dict)
        or plan.get("schema") != "external-evaluation-v1"
        or plan.get("plan_hash") != _binding(run, plan)
    ):
        raise conflict()
    return plan


async def _rows(session, run):
    rows = (
        await session.execute(
            select(Case, Item.case_key, Variant.agent_version_id, Variant.resolved_spec_hash)
            .join(
                Item, (Case.dataset_item_id == Item.id) & (Case.workspace_id == Item.workspace_id)
            )
            .join(
                Variant,
                (Case.experiment_variant_id == Variant.id)
                & (Case.workspace_id == Variant.workspace_id),
            )
            .where(
                Case.workspace_id == run.workspace_id,
                Case.experiment_run_id == run.id,
                Item.dataset_version_id == run.dataset_version_id,
                Item.split == run.split,
                Variant.experiment_id == run.experiment_id,
            )
            .order_by(Item.ordinal, Item.id, Variant.ordinal, Variant.id, Case.repetition_index)
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        len(rows) != validate_plan(run)["planned"]
        or canonical_json_hash([_trial(*row) for row in rows])
        != run.external_execution["trials_hash"]
    ):
        raise conflict("The frozen trial plan has changed.")
    signed = run.external_execution["channel"] in COLLECTOR_CHANNELS
    seen_evidence = set()
    for case, _, version, spec in rows:
        _validate_receipt(case, version, spec, run.external_execution)
        if signed and "external" in (case.observation or {}):
            artifact = case.observation["external"]["evidence_hash"]
            if artifact in seen_evidence:
                raise conflict()
            seen_evidence.add(artifact)
    if seen_evidence and len(seen_evidence) != len(rows):
        raise conflict("Incomplete collector batch.")
    return rows


def _validate_receipt(case, version, spec, plan):
    """Never promote a stale cached verdict over the original check evidence."""
    observation = case.observation or {}
    proof = observation.get("external")
    if proof is None:
        if (
            "external_review" in observation
            or case.status == "SUCCEEDED"
            or ("external" in observation and plan["channel"] in COLLECTOR_CHANNELS)
        ):
            raise conflict()
        return
    try:
        original_cost = proof.get("cost_cny")
        receipt = Receipt(
            case_execution_key=case.case_execution_key,
            agent_version_id=version,
            resolved_spec_hash=spec,
            evidence_hash=proof["evidence_hash"],
            checks=proof["checks"],
            status=proof["status"],
            latency_ms=case.latency_ms,
            milestones=proof.get("milestones", {}),
            cost_cny=original_cost,
            collector_signature=proof.get("collector_signature"),
        )
        # Legacy rows did not retain the decimal spelling used in their digest.
        if "cost_cny" in proof:
            amount = Decimal(original_cost) if original_cost is not None else None
            if amount != case.cost_amount or receipt.digest(plan) != proof["receipt_hash"]:
                raise conflict()
        elif (
            receipt.milestones
            or plan["channel"] in COLLECTOR_CHANNELS
            or receipt.collector_signature is not None
            or receipt.checks.keys() & _NEW_CHECKS
        ):
            raise conflict()
        if receipt._outcome(plan["channel"]) != (proof["verdict"], proof["reason"]):
            raise conflict()
    except (ValidationError, KeyError, AttributeError, TypeError):
        raise conflict() from None


def _trial(case, key, version, spec):
    return {
        "case_execution_key": case.case_execution_key,
        "case_key": key,
        "variant_id": str(case.experiment_variant_id),
        "repetition_index": case.repetition_index,
        "agent_version_id": str(version),
        "resolved_spec_hash": spec,
    }


async def register(session: AsyncSession, context, experiment_id: UUID, request: ExternalPlan):
    actor = require_writer(context)
    service = ExperimentService()
    exp = await service.get_experiment(
        session, context=context, experiment_id=experiment_id, for_update=True
    )
    if exp.purpose == "RELEASE_GATE":
        raise conflict("External attestations cannot qualify a release.")
    existing = await session.scalar(
        select(Run).where(
            Run.workspace_id == exp.workspace_id, Run.external_request_id == request.request_id
        )
    )
    if existing:
        plan = validate_plan(existing)
        if (
            existing.experiment_id != experiment_id
            or existing.created_by != actor
            or any(plan.get(k) != v for k, v in request.model_dump(mode="json").items())
        ):
            raise conflict()
        return _manifest(existing, [_trial(*row) for row in await _rows(session, existing)])
    # The receipt protocol does not attest token totals or enforce per-case deadlines.
    # Reject incompatible budgets before allocating any HOLDOUT exposure.
    if any(exp.budget_policy.get(k) is not None for k in ("max_tokens", "case_timeout_seconds")):
        raise conflict("This external executor cannot attest the frozen execution limits.")
    # Pin the server's trust anchor before allocating exposure. Historical checks
    # and idempotent retries use the original plan even after a key rotation.
    collector_key = _collector_public_key() if request.channel in COLLECTOR_CHANNELS else None
    variants = await service.list_variants(session, context=context, experiment_id=experiment_id)
    items = (
        await session.execute(
            select(Item.id, Item.case_key)
            .where(
                Item.workspace_id == exp.workspace_id,
                Item.dataset_version_id == exp.dataset_version_id,
                Item.split == exp.split,
            )
            .order_by(Item.ordinal, Item.id)
            .limit(MAX_TRIALS + 1)
        )
    ).all()
    if not 1 <= len(items) * len(variants) * exp.repetitions <= MAX_TRIALS:
        raise conflict("External plans require between 1 and 2000 trials.")
    limit = exp.budget_policy.get("max_cost_amount")
    wall = exp.budget_policy.get("max_wall_seconds")
    if (limit is not None and Decimal(request.max_cost_cny) > Decimal(str(limit))) or (
        wall is not None and request.ttl_seconds > float(wall)
    ):
        raise conflict("External plan exceeds the frozen limits.")
    run, index = await service.create_run(
        session, context=context, experiment_id=experiment_id, commit=False
    )
    if run.profile_version_id:
        from packages.evaluation.scoring.service import recheck_strict_run

        await recheck_strict_run(session, run)
    now = datetime.now(UTC)
    run.status = "RUNNING"
    run.started_at = now
    run.lease_expires_at = now + timedelta(seconds=request.ttl_seconds)
    trials = []
    for item_id, key in items:
        for variant in variants:
            for i in range(run.repetitions):
                case = Case(
                    workspace_id=run.workspace_id,
                    experiment_run_id=run.id,
                    experiment_variant_id=variant.id,
                    dataset_item_id=item_id,
                    repetition_index=i,
                    case_execution_key=case_execution_key(run.id, variant.id, item_id, i),
                    status="PENDING",
                )
                session.add(case)
                trials.append(
                    _trial(case, key, variant.agent_version_id, variant.resolved_spec_hash)
                )
    run.external_request_id = request.request_id
    plan = {
        **request.model_dump(mode="json"),
        "schema": "external-evaluation-v1",
        "expires_at": run.lease_expires_at.isoformat(),
        "planned": len(trials),
        "exposure_index": index,
        "trials_hash": canonical_json_hash(trials),
    }
    if collector_key is not None:
        plan["collector_public_key"] = collector_key
    run.external_execution = {**plan, "plan_hash": _binding(run, plan)}
    manifest = _manifest(run, trials)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise conflict() from exc
    return manifest


def _manifest(run, trials):
    return {
        **run.external_execution,
        "run_id": str(run.id),
        "status": run.status,
        "trials": trials,
        "git_commit": run.git_commit,
        "experiment_spec_hash": run.experiment_spec_hash,
        "dataset_hash": run.dataset_hash,
        "required_checks": sorted(REQUIRED[run.external_execution["channel"]]),
    }


async def _locked(session, context, run_id):
    actor = require_writer(context)
    run = await session.scalar(
        select(Run)
        .where(
            Run.id == run_id,
            Run.workspace_id == ExperimentService._workspace_id(context),
            Run.external_request_id.is_not(None),
            Run.created_by == actor,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise AgentHubError("EXTERNAL_EVALUATION_NOT_FOUND", "The external run was not found.", 404)
    validate_plan(run)
    return run


async def deliver(session, context, run_id, payload: Delivery):
    run = await _locked(session, context, run_id)
    plan = run.external_execution
    if (payload.plan_hash, payload.method_hash, payload.client_build) != (
        plan["plan_hash"],
        plan["method_hash"],
        plan["client_build"],
    ):
        raise conflict()
    rows = await _rows(session, run)
    by_key = {case.case_execution_key: (case, version, spec) for case, _, version, spec in rows}
    if plan["channel"] in COLLECTOR_CHANNELS and len(payload.receipts) != plan["planned"]:
        raise conflict("Collector delivery must cover the entire plan.")
    now = datetime.now(UTC)
    pending = {}
    evidence = {
        case.observation["external"]["evidence_hash"]: key
        for key, (case, _, _) in by_key.items()
        if "external" in case.observation
    }
    for receipt in payload.receipts:
        key = receipt.case_execution_key
        if key not in by_key or key in pending:
            raise conflict("Unexpected or duplicated trial.")
        case, version, spec = by_key[key]
        if version != receipt.agent_version_id or receipt.resolved_spec_hash != spec:
            raise conflict()
        if evidence.setdefault(receipt.evidence_hash, key) != key:
            raise conflict("Each trial requires its own evidence artifact.")
        digest = receipt.digest(plan)
        pending[key] = (receipt, digest, receipt._outcome(plan["channel"]))
        if case.observation.get("external", {}).get("receipt_hash") == digest:
            continue
        if (
            case.status != "PENDING"
            or run.status != "RUNNING"
            or now >= datetime.fromisoformat(plan["expires_at"])
        ):
            raise conflict("This trial is closed or the receipt conflicts with its original.")
    # Validate the whole batch before changing a single row. Never retry a remote action.
    accepted = 0
    for key, (receipt, digest, outcome) in pending.items():
        case = by_key[key][0]
        if case.status != "PENDING":
            continue
        accepted += 1
        verdict, reason = outcome
        case.observation = {
            "external": {
                "receipt_hash": digest,
                "evidence_hash": receipt.evidence_hash,
                "status": receipt.status,
                "verdict": verdict,
                "reason": reason,
                "checks": receipt.checks,
                "milestones": receipt.milestones,
                "cost_cny": receipt.cost_cny,
                **(
                    {"collector_signature": receipt.collector_signature}
                    if receipt.collector_signature is not None
                    else {}
                ),
            }
        }
        case.status = {"FINAL": "SUCCEEDED", "CANCELLED": "CANCELLED"}.get(receipt.status, "FAILED")
        if receipt.status != "FINAL":
            case.failure_code = "EXTERNAL_" + receipt.status
        case.latency_ms = receipt.latency_ms
        if receipt.cost_cny is not None:
            case.cost_amount = Decimal(receipt.cost_cny)
            case.cost_currency = "CNY"
        case.completed_at = now
    spent = sum((row[0].cost_amount or Decimal(0) for row in rows), Decimal(0))
    if accepted and (
        spent > Decimal(plan["max_cost_cny"]) or all(row[0].status != "PENDING" for row in rows)
    ):
        await close_external(session, run, now=now)
    result = {
        "run_id": run.id,
        "status": run.status,
        "accepted": accepted,
        "duplicates": len(pending) - accepted,
    }
    await session.commit()
    return result


async def close_external(session, run, *, now, expired=False, cancelled=False):
    """Caller holds the parent lock. Keep absent receipts in the planned denominator."""
    plan = validate_plan(run)
    await session.flush()
    await session.execute(
        update(Case)
        .where(
            Case.workspace_id == run.workspace_id,
            Case.experiment_run_id == run.id,
            Case.status == "PENDING",
        )
        .values(
            status="CANCELLED" if cancelled else "FAILED",
            failure_code="EXTERNAL_MISSING",
            completed_at=now,
        )
    )
    total, known, amount, failures = (
        await session.execute(
            select(
                func.count(Case.id),
                func.count(Case.cost_amount),
                func.sum(Case.cost_amount),
                func.count(Case.id).filter(Case.status != "SUCCEEDED"),
            ).where(Case.workspace_id == run.workspace_id, Case.experiment_run_id == run.id)
        )
    ).one()
    if total != plan["planned"]:
        raise conflict()
    code = None
    if expired:
        code = "EXTERNAL_EXPIRED"
    elif amount is not None and amount > Decimal(plan["max_cost_cny"]):
        code = "EXTERNAL_OVER_BUDGET"
    elif failures:
        code = "EXTERNAL_INCOMPLETE"
    elif known != total:
        code = "EXTERNAL_COST_UNKNOWN"
    run.status = "CANCELLED" if cancelled else ("FAILED" if code else "SUCCEEDED")
    run.failure_code = None if cancelled else code
    run.completed_at = now
    run.lease_expires_at = None


async def finish(session, context, run_id, plan_hash):
    run = await _locked(session, context, run_id)
    if run.external_execution["plan_hash"] != plan_hash:
        raise conflict()
    if run.status == "RUNNING":
        now = datetime.now(UTC)
        await close_external(
            session,
            run,
            now=now,
            expired=now >= datetime.fromisoformat(run.external_execution["expires_at"]),
        )
    result = {"run_id": run.id, "status": run.status}
    await session.commit()
    return result


async def review(session, context, run_id, payload: ReviewBatch):
    """Record one immutable second opinion without changing the executor's outcome."""
    for grant in ("evaluation_manage", "evaluation_read"):
        ExperimentService._require_permission(context, grant)
    actor = ExperimentService._user_id(context)
    run = await session.scalar(
        select(Run)
        .where(
            Run.id == run_id,
            Run.workspace_id == ExperimentService._workspace_id(context),
            Run.external_request_id.is_not(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise AgentHubError("EXTERNAL_EVALUATION_NOT_FOUND", "The external run was not found.", 404)
    if actor == run.created_by:
        raise AgentHubError("FORBIDDEN", "The executor cannot review its own receipts.", 403)
    if validate_plan(run)["plan_hash"] != payload.plan_hash or run.status not in (
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    ):
        raise conflict()
    rows = await _rows(session, run)
    cases = {case.case_execution_key: case for case, *_ in rows}
    used = set()
    for case in cases.values():
        for field, key in (("external", "evidence_hash"), ("external_review", "review_hash")):
            if entry := case.observation.get(field):
                used.add(entry[key])
    pending = []
    seen = set()
    for item in payload.reviews:
        key = item.case_execution_key
        if key not in cases or key in seen:
            raise conflict()
        seen.add(key)
        case = cases[key]
        proof = case.observation.get("external")
        if not proof or proof["evidence_hash"] != item.evidence_hash or proof["status"] != "FINAL":
            raise conflict("A review requires the original delivered final.")
        decision = {
            **item.model_dump(mode="json"),
            "reviewer_id": str(actor),
            "plan_hash": payload.plan_hash,
            "receipt_hash": proof["receipt_hash"],
        }
        if case.observation.get("external_review") == decision:
            continue
        if "external_review" in case.observation or item.review_hash in used:
            raise conflict("Review already recorded or review artifact reused.")
        used.add(item.review_hash)
        pending.append((case, decision))
    for case, decision in pending:
        case.observation = {**case.observation, "external_review": decision}
    response = {
        "run_id": run.id,
        "status": run.status,
        "accepted": len(pending),
        "duplicates": len(seen) - len(pending),
    }
    await session.commit()
    return response


def _milestone_stats(rows, name):
    # Nearest observed rank, shared with the operator's small-cohort summaries.
    times = sorted(r["milestones"][name] for r in rows if name in r.get("milestones", {}))
    n = len(times)
    return {
        "count": n,
        "p50_ms": times[(50 * n - 1) // 100] if n else None,
        "p95_ms": times[(95 * n - 1) // 100] if n else None,
    }


def summarize(rows, *, milestones=()):
    n = len(rows)
    finals = sum(r["status"] == "FINAL" for r in rows)
    passed = sum(r.get("verdict") == "PASS" for r in rows)
    failed = sum(r.get("verdict") == "FAIL" for r in rows)
    costs = [Decimal(r["cost_cny"]) for r in rows if r["cost_cny"] is not None]
    amount = sum(costs, Decimal(0)) if len(costs) == n else None
    times = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    missing = sum(r.get("verdict") is None for r in rows)
    verdicts = get_args(Verdict)
    matrix = {primary: dict.fromkeys(verdicts, 0) for primary in verdicts}
    reviewed = 0
    for row in rows:
        primary, secondary = row.get("verdict"), row.get("review_verdict")
        if primary in verdicts and secondary in verdicts:
            matrix[primary][secondary] += 1
            reviewed += 1
    confirmed = matrix["PASS"]["PASS"]
    both_inconclusive = matrix["INCONCLUSIVE"]["INCONCLUSIVE"]
    differences = reviewed - confirmed - matrix["FAIL"]["FAIL"] - both_inconclusive
    disagreements = matrix["PASS"]["FAIL"] + matrix["FAIL"]["PASS"]
    return {
        "reviewed": reviewed,
        "unreviewed": n - reviewed,
        "review_matrix": matrix,
        "review_differences": differences,
        "one_inconclusive": differences - disagreements,
        "both_inconclusive": both_inconclusive,
        "confirmed_passed": confirmed,
        "confirmed_strict_rate": confirmed / n,
        "disagreements": disagreements,
        "planned": n,
        "reported": n - missing,
        "finals": finals,
        "passed": passed,
        "failed": failed,
        "unknown": n - passed - failed - missing,
        "missing": missing,
        "strict_rate": passed / n,
        "completion_rate": finals / n,
        "conditional_rate": passed / finals if finals else None,
        "p50_ms": percentile(times, 0.5),
        "p95_ms": percentile(times, 0.95),
        "latency_count": len(times),
        "milestones": {name: _milestone_stats(rows, name) for name in milestones},
        "cost_cny": str(amount) if amount is not None else None,
        "cost_per_pass_cny": format(amount / passed, ".8f")
        if amount is not None and passed
        else None,
        "cost_per_confirmed_pass_cny": format(amount / confirmed, ".8f")
        if amount is not None and confirmed
        else None,
    }


async def report(session, context, run_id):
    ExperimentService._require_permission(context, "evaluation_read")
    # Receipts, expiry and cancellation serialize on this parent. Hold a shared lock
    # through the row read so the counts and terminal state describe the same instant.
    run = await session.scalar(
        select(Run)
        .where(Run.workspace_id == ExperimentService._workspace_id(context), Run.id == run_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if run is None or run.external_execution is None:
        raise AgentHubError("EXTERNAL_EVALUATION_NOT_FOUND", "The external run was not found.", 404)
    plan = validate_plan(run)
    rows = []
    frozen = await _rows(session, run)
    for case, key, _, _ in frozen:
        proof = case.observation.get("external", {})
        second = case.observation.get("external_review", {})
        if second and (
            second.get("plan_hash") != plan["plan_hash"]
            or second.get("reviewer_id") in (None, str(run.created_by))
            or second.get("case_execution_key") != case.case_execution_key
            or second.get("receipt_hash") != proof.get("receipt_hash")
            or second.get("evidence_hash") != proof.get("evidence_hash")
        ):
            raise conflict()
        rows.append(
            {
                "case_key": key,
                "case_execution_key": case.case_execution_key,
                "review_verdict": second.get("verdict"),
                "review_hash": second.get("review_hash"),
                "variant_id": case.experiment_variant_id,
                "repetition_index": case.repetition_index,
                "status": proof.get("status", "PENDING" if run.status == "RUNNING" else "UNKNOWN"),
                "verdict": proof.get("verdict"),
                "reason": proof.get("reason") if proof else case.failure_code,
                "latency_ms": case.latency_ms,
                "milestones": proof.get("milestones", {}),
                "cost_cny": str(case.cost_amount) if case.cost_amount is not None else None,
                "checks": proof.get("checks", {}),
                "evidence_hash": proof.get("evidence_hash"),
            }
        )
    try:
        reliability = summarize_plan_coverage(
            [_trial(*entry) for entry in frozen],
            rows,
            repetitions=run.repetitions,
            required_checks=REQUIRED[plan["channel"]],
        )
    except ValueError:
        raise conflict("Invalid external trial coverage.") from None
    return {
        "run_id": run.id,
        "status": run.status,
        "plan_hash": plan["plan_hash"],
        "channel": plan["channel"],
        "client_build": plan["client_build"],
        "expires_at": plan["expires_at"],
        "summary": summarize(rows, milestones=MILESTONES[plan["channel"]]),
        "reliability": reliability,
        "rows": rows,
    }
