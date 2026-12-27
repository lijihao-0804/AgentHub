"""Durable M7-C experiment execution primitives.

The database is the source of truth.  Celery only transports an experiment run id;
workers rebuild the frozen execution plan from the persisted M7-B records.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, DisconnectionError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import DispatchFence, bind_dispatch_fence
from packages.evaluation.build_identity import (
    BuildIdentityProvider,
    EnvironmentBuildIdentityProvider,
)
from packages.evaluation.cancellation import close_approval_wait, request_cancellation
from packages.evaluation.case_budget_execution import reservation_unavailable
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.drivers import (
    AgentRuntimeEvaluationDriver,
    CaseExecutionDriver,
    CaseExecutionObservation,
    DeterministicEvaluationDriver,
    PreparedCaseExecution,
    _model_attempt,
    _safe_model_attempt_projection,
    recover_runtime_case,
)
from packages.evaluation.dynamic_simulator import combined_simulator_billing
from packages.evaluation.interactive_layer2 import combined_case_billing
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity, InteractiveLifecycle
from packages.evaluation.interactive_observation import observation_from_envelope, with_cleanup
from packages.evaluation.models import (
    EvaluationCaseResultStatus,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
    EvaluationExperimentVariant,
    PricingSnapshot,
)
from packages.evaluation.paired_order import (
    BLOCK_SIZE,
    PAIRED_WAVES_V1,
    frozen_case_order,
    verify_case_order,
)
from packages.evaluation.pricing import (
    PricingChainError,
    load_pricing_snapshots,
    pricing_snapshot_ids_from_metadata,
    resolve_case_pricing,
    validate_frozen_pricing_chain,
)
from packages.evaluation.reproducibility import (
    case_execution_key,
    experiment_spec_hash,
    normalize_knowledge_snapshots,
    variant_hash,
)
from packages.knowledge.models import KnowledgeSnapshot
from packages.observability import NoopTraceSink
from packages.observability.contracts import TraceSink, TraceSpan

logger = logging.getLogger(__name__)
_TERMINAL_AGENT_STATUSES = frozenset({"SUCCEEDED", "FAILED", "NEEDS_ATTENTION", "CANCELLED"})


@dataclass(frozen=True)
class RunProgress:
    total: int
    pending: int
    running: int
    completed: int
    failed: int
    cancelled: int

    @property
    def progress(self) -> float:
        return (
            1.0 if self.total == 0 else (self.completed + self.failed + self.cancelled) / self.total
        )


@dataclass(frozen=True)
class _RunExecutionPolicy:
    max_concurrency: int = 1
    case_timeout_seconds: float | None = None
    max_cost_amount: Decimal | None = None
    max_tokens: int | None = None
    max_wall_seconds: float | None = None
    case_order: str | None = None
    max_cost_currency: str | None = None
    # Server-attested upper bounds, never accepted from the budget policy JSON.
    interactive_caps: dict[UUID, Decimal] | None = None


@dataclass(frozen=True)
class _CostPlan:
    currency: str
    interactive_caps: dict[UUID, Decimal]


def _case_fits(policy: _RunExecutionPolicy, item_id: UUID, spent: Decimal | None) -> bool:
    cap = (policy.interactive_caps or {}).get(item_id)
    if cap is None:
        return True
    return (
        policy.max_cost_currency == "CNY"
        and policy.max_cost_amount is not None
        and spent is not None
        and spent + cap <= policy.max_cost_amount
    )


def _parse_run_execution_policy(
    raw: dict[str, Any] | None,
    *,
    settings: Settings,
) -> _RunExecutionPolicy:
    """Parse runner controls from the frozen run budget policy.

    Empty policies retain the historical serial, unbounded runner behavior.  The
    settings fallbacks are intentionally read dynamically so tests and deployments
    can provide runner defaults without changing the persisted experiment contract.
    """

    if raw is not None and not isinstance(raw, dict):
        raise ValueError("Invalid evaluation budget policy")
    policy = raw or {}

    def value(name: str, default: Any = None) -> Any:
        if name in policy:
            return policy[name]
        return getattr(settings, f"evaluation_runner_{name}", default)

    max_concurrency = value("max_concurrency", 1)
    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int):
        raise ValueError("max_concurrency must be an integer between 1 and 32")
    if not 1 <= max_concurrency <= 32:
        raise ValueError("max_concurrency must be an integer between 1 and 32")

    def finite_seconds(name: str) -> float | None:
        raw_value = value(name)
        if raw_value is None:
            return None
        if isinstance(raw_value, bool):
            raise ValueError(f"{name} must be a non-negative finite number")
        try:
            parsed = float(raw_value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{name} must be a non-negative finite number") from None
        if not isfinite(parsed) or parsed < 0:
            raise ValueError(f"{name} must be a non-negative finite number")
        return parsed

    max_cost_amount: Decimal | None = None
    raw_cost = value("max_cost_amount")
    if raw_cost is not None:
        try:
            max_cost_amount = Decimal(str(raw_cost))
        except (InvalidOperation, ValueError):
            raise ValueError("max_cost_amount must be a non-negative finite decimal") from None
        if not max_cost_amount.is_finite() or max_cost_amount < 0:
            raise ValueError("max_cost_amount must be a non-negative finite decimal")

    currency = value("max_cost_currency")
    if currency is not None and (
        max_cost_amount is None
        or not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isascii()
        or not currency.isalpha()
        or not currency.isupper()
    ):
        raise ValueError("max_cost_currency requires a cost ceiling and three uppercase letters")
    max_tokens = value("max_tokens")
    if max_tokens is not None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 0:
            raise ValueError("max_tokens must be a non-negative integer")

    return _RunExecutionPolicy(
        max_concurrency=max_concurrency,
        case_timeout_seconds=finite_seconds("case_timeout_seconds"),
        max_cost_amount=max_cost_amount,
        max_cost_currency=currency,
        max_tokens=max_tokens,
        max_wall_seconds=finite_seconds("max_wall_seconds"),
        case_order=frozen_case_order(policy),
    )


def _claim_order(order: str | None) -> tuple:
    """Pending-row priority only. Locks and parallel workers can change arrival order."""
    item = EvaluationDatasetItem.ordinal
    arm = EvaluationExperimentVariant.ordinal
    wave = EvaluationExperimentCaseResult.repetition_index
    if order is None:
        return item, arm, wave
    if order != PAIRED_WAVES_V1:
        raise ValueError("Unsupported evaluation case_order")
    # Invert order_slots: the leading arm has the same parity as item + wave.
    visit = (arm + item + wave) % 2
    return wave, item // BLOCK_SIZE, visit, item


def _now() -> datetime:
    return datetime.now(UTC)


_detached_drivers: set[asyncio.Task] = set()


def _discard_driver(task: asyncio.Task) -> None:
    _detached_drivers.discard(task)
    if not task.cancelled():
        task.exception()


def _stop_task(task: asyncio.Task) -> None:
    """Forward cancellation now, then interrupt a swallowed cancellation after grace."""
    task.cancel()
    _detached_drivers.add(task)
    retry = asyncio.get_running_loop().call_later(0.25, task.cancel)

    def finished(done: asyncio.Task) -> None:
        retry.cancel()
        _discard_driver(done)

    task.add_done_callback(finished)


class _DriverStuck(Exception):
    pass


class _FenceLost(Exception):
    pass


class ExperimentRunner:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        driver: CaseExecutionDriver | None = None,
        trace_sink: TraceSink | None = None,
        build_identity_provider: BuildIdentityProvider | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.driver = driver or DeterministicEvaluationDriver()
        self.trace_sink = trace_sink or NoopTraceSink()
        self.build_identity_provider = build_identity_provider or EnvironmentBuildIdentityProvider()

    async def prepare_run(self, session: AsyncSession, *, run_id: UUID) -> int:
        run = await session.scalar(
            select(EvaluationExperimentRun)
            .where(EvaluationExperimentRun.id == run_id)
            .with_for_update()
        )
        if run is None or getattr(run, "external_execution", None) is not None:
            return 0
        if run.status not in {
            EvaluationExperimentRunStatus.QUEUED,
            EvaluationExperimentRunStatus.RUNNING,
        }:
            await session.rollback()
            return 0
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant)
                .where(
                    EvaluationExperimentVariant.workspace_id == run.workspace_id,
                    EvaluationExperimentVariant.experiment_id == run.experiment_id,
                )
                .order_by(EvaluationExperimentVariant.ordinal, EvaluationExperimentVariant.id)
            )
        )
        items = list(
            await session.scalars(
                select(EvaluationDatasetItem)
                .where(
                    EvaluationDatasetItem.workspace_id == run.workspace_id,
                    EvaluationDatasetItem.dataset_version_id == run.dataset_version_id,
                    EvaluationDatasetItem.split == run.split,
                )
                .order_by(EvaluationDatasetItem.ordinal, EvaluationDatasetItem.id)
            )
        )
        rows = [
            {
                "id": uuid4(),
                "workspace_id": run.workspace_id,
                "experiment_run_id": run.id,
                "experiment_variant_id": variant.id,
                "dataset_item_id": item.id,
                "repetition_index": repetition_index,
                "case_execution_key": case_execution_key(
                    run.id, variant.id, item.id, repetition_index
                ),
                "status": EvaluationCaseResultStatus.PENDING,
                "observation": {},
            }
            for item in items
            for variant in variants
            for repetition_index in range(run.repetitions)
        ]
        if rows:
            await session.execute(
                insert(EvaluationExperimentCaseResult)
                .values(rows)
                .on_conflict_do_nothing(
                    index_elements=[
                        "workspace_id",
                        "experiment_run_id",
                        "experiment_variant_id",
                        "dataset_item_id",
                        "repetition_index",
                    ]
                )
            )
        await session.commit()
        return len(rows)

    async def bind_case_agent_run(
        self,
        session: AsyncSession,
        *,
        case_id: UUID,
        run_id: UUID,
        agent_run_id: UUID,
        owner: str,
        generation: int,
        preparation_observation: dict[str, Any] | None = None,
    ) -> bool:
        values: dict[str, Any] = {"agent_run_id": agent_run_id}
        if preparation_observation is not None:
            values["observation"] = preparation_observation
        result = await session.execute(
            update(EvaluationExperimentCaseResult)
            .where(
                EvaluationExperimentCaseResult.id == case_id,
                EvaluationExperimentCaseResult.experiment_run_id == run_id,
                EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
                EvaluationExperimentCaseResult.lease_owner == owner,
                EvaluationExperimentCaseResult.lease_generation == generation,
                or_(
                    EvaluationExperimentCaseResult.agent_run_id.is_(None),
                    EvaluationExperimentCaseResult.agent_run_id == agent_run_id,
                ),
                _current_run_fence(run_id, owner, generation),
            )
            .values(**values)
        )
        await session.commit()
        return result.rowcount == 1

    async def claim_run(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str,
        lease_seconds: int,
    ) -> bool:
        now = _now()
        result = await session.execute(
            update(EvaluationExperimentRun)
            .where(
                EvaluationExperimentRun.id == run_id,
                EvaluationExperimentRun.external_execution.is_(None),
                or_(
                    EvaluationExperimentRun.status == EvaluationExperimentRunStatus.QUEUED,
                    and_(
                        EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING,
                        EvaluationExperimentRun.lease_expires_at.is_not(None),
                        EvaluationExperimentRun.lease_expires_at <= now,
                    ),
                ),
            )
            .values(
                status=EvaluationExperimentRunStatus.RUNNING,
                lease_owner=owner,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                heartbeat_at=now,
                started_at=func.coalesce(EvaluationExperimentRun.started_at, now),
                attempt_count=EvaluationExperimentRun.attempt_count + 1,
                lease_generation=EvaluationExperimentRun.lease_generation + 1,
            )
        )
        await session.commit()
        return result.rowcount == 1

    async def recover_inflight_cases(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str | None = None,
        generation: int | None = None,
    ) -> None:
        parent = await session.scalar(
            select(EvaluationExperimentRun)
            .where(EvaluationExperimentRun.id == run_id)
            .with_for_update()
        )
        if owner is not None and (
            parent is None
            or parent.status != EvaluationExperimentRunStatus.RUNNING
            or parent.lease_owner != owner
            or parent.lease_generation != generation
            or parent.lease_expires_at is None
            or parent.lease_expires_at <= _now()
        ):
            await session.rollback()
            return
        recovered_results = []
        cases = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult)
                .where(
                    EvaluationExperimentCaseResult.experiment_run_id == run_id,
                    EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
                )
                .with_for_update()
            )
        )
        for case in cases:
            item = await session.scalar(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == case.workspace_id,
                    EvaluationDatasetItem.id == case.dataset_item_id,
                )
            )
            if item is not None and item.category == "INTERACTIVE":
                recovered = await InteractiveLifecycle(self.session_factory).recover_case(
                    session, case
                )
                envelope = recovered.get("envelope")
                if recovered.get("agent_run_id"):
                    recovered_run_id = UUID(recovered["agent_run_id"])
                    if case.agent_run_id is not None and case.agent_run_id != recovered_run_id:
                        envelope = None
                    else:
                        case.agent_run_id = recovered_run_id
                case.observed_agent_status = recovered.get("observed_agent_status")
                case.observed_agent_failure_code = recovered.get("observed_agent_failure_code")
                if envelope is not None and parent is not None:
                    case.lease_owner = parent.lease_owner
                    case.lease_generation = parent.lease_generation
                    recovered_results.append(
                        (
                            case.id,
                            parent.lease_owner,
                            parent.lease_generation,
                            observation_from_envelope(
                                with_cleanup(envelope, recovered["cleanup_status"])
                            ),
                        )
                    )
                else:
                    case.status = EvaluationCaseResultStatus.FAILED
                    case.failure_code = "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED"
                    case.safe_failure_message = "The interactive episode requires reconciliation."
                    case.observation = _interactive_recovery_projection(recovered)
                    case.completed_at = _now()
                continue
            if item is not None and item.category == "MULTI_STEP" and "scenario" in item.input:
                # A linked first turn being terminal cannot prove the whole
                # conversation finished. Never replay fixtures or mark partial
                # scenario work successful after a worker lease is lost.
                case.status = EvaluationCaseResultStatus.FAILED
                case.failure_code = "EVALUATION_SCENARIO_RECOVERY_REQUIRED"
                case.safe_failure_message = "The scenario requires durable outcome reconciliation."
                case.completed_at = _now()
                continue
            if case.agent_run_id is None:
                case.status = EvaluationCaseResultStatus.FAILED
                case.failure_code = "EVALUATION_AGENT_RUN_MISSING"
                case.safe_failure_message = "The evaluation case lost its durable AgentRun link."
                case.completed_at = _now()
                continue
            agent_run = await session.scalar(
                select(AgentRun).where(
                    AgentRun.workspace_id == case.workspace_id,
                    AgentRun.id == case.agent_run_id,
                )
            )
            if agent_run is None:
                case.status = EvaluationCaseResultStatus.FAILED
                case.failure_code = "EVALUATION_AGENT_RUN_MISSING"
                case.safe_failure_message = "The linked AgentRun was not found."
                case.completed_at = _now()
                continue
            if agent_run.status not in _TERMINAL_AGENT_STATUSES:
                case.status = EvaluationCaseResultStatus.FAILED
                case.failure_code = "EVALUATION_AGENT_RUN_RECOVERY_REQUIRED"
                case.safe_failure_message = (
                    "The linked AgentRun was not terminal after lease recovery."
                )
                case.completed_at = _now()
                continue
            if parent is None or item is None or case.workspace_id != parent.workspace_id:
                projected = None
            else:
                projected = await recover_runtime_case(
                    session, run=parent, case=case, item=item, agent_run=agent_run
                )
            if projected is None:
                case.status = EvaluationCaseResultStatus.FAILED
                case.failure_code = "EVALUATION_AGENT_RUN_RECOVERY_REQUIRED"
                case.safe_failure_message = "The linked execution could not be verified."
                case.completed_at = _now()
                continue
            # Remain RUNNING until the same fenced settlement as live execution.
            # A second crash before that write can safely repeat this projection.
            case.lease_owner = parent.lease_owner
            case.lease_generation = parent.lease_generation
            recovered_results.append(
                (case.id, parent.lease_owner, parent.lease_generation, projected)
            )
        await session.commit()

        for case_id, owner, generation, observation in recovered_results:
            await self.complete_case(
                session,
                case_id=case_id,
                run_id=run_id,
                owner=owner,
                generation=generation,
                observation=observation,
            )

    async def heartbeat(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str,
        generation: int | None = None,
        lease_seconds: int,
    ) -> bool:
        now = _now()
        result = await session.execute(
            update(EvaluationExperimentRun)
            .where(
                EvaluationExperimentRun.id == run_id,
                EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING,
                EvaluationExperimentRun.lease_owner == owner,
                EvaluationExperimentRun.lease_expires_at > now,
                *(
                    (EvaluationExperimentRun.lease_generation == generation,)
                    if generation is not None
                    else ()
                ),
            )
            .values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=lease_seconds))
        )
        await session.commit()
        return result.rowcount == 1

    async def claim_case(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str,
        generation: int | None = None,
        _policy: _RunExecutionPolicy | None = None,
    ) -> EvaluationExperimentCaseResult | None:
        run = EvaluationExperimentRun
        # Standalone callers have no dispatch preflight. Read the same frozen
        # policy without making every worker do a second round trip per case.
        if _policy is not None and generation is not None:
            order = _policy.case_order
        else:
            lease = await session.execute(
                select(run.lease_generation, run.budget_policy).where(
                    run.id == run_id,
                    run.lease_owner == owner,
                    run.status == EvaluationExperimentRunStatus.RUNNING,
                    run.lease_expires_at > _now(),
                )
            )
            current = lease.one_or_none()
            if current is None or (
                generation is not None and generation != current.lease_generation
            ):
                await session.rollback()
                return None
            generation = current.lease_generation
            order = frozen_case_order(current.budget_policy)
        result = await session.execute(
            select(EvaluationExperimentCaseResult, run.budget_policy)
            .where(
                EvaluationExperimentCaseResult.experiment_run_id == run_id,
                EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.PENDING,
                EvaluationExperimentRun.id == run_id,
                EvaluationExperimentRun.lease_owner == owner,
                EvaluationExperimentRun.lease_generation == generation,
                EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING,
                EvaluationExperimentRun.lease_expires_at > _now(),
            )
            .join(
                EvaluationExperimentRun,
                and_(
                    EvaluationExperimentRun.workspace_id
                    == EvaluationExperimentCaseResult.workspace_id,
                    EvaluationExperimentRun.id == EvaluationExperimentCaseResult.experiment_run_id,
                ),
            )
            .join(
                EvaluationDatasetItem,
                and_(
                    EvaluationDatasetItem.workspace_id
                    == EvaluationExperimentCaseResult.workspace_id,
                    EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id,
                ),
            )
            .join(
                EvaluationExperimentVariant,
                and_(
                    EvaluationExperimentVariant.workspace_id
                    == EvaluationExperimentCaseResult.workspace_id,
                    EvaluationExperimentVariant.id
                    == EvaluationExperimentCaseResult.experiment_variant_id,
                ),
            )
            .order_by(
                *_claim_order(order),
                EvaluationExperimentCaseResult.id,
            )
            .limit(1)
            .with_for_update(of=EvaluationExperimentCaseResult, skip_locked=True)
        )
        claimed = result.one_or_none()
        if claimed is None:
            await session.rollback()
            return None
        row, budget = claimed
        try:
            stored_order = frozen_case_order(budget)
        except ValueError:
            await session.rollback()
            raise
        if stored_order != order:
            await session.rollback()
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The evaluation case order changed during dispatch.",
                409,
            )
        row.status = EvaluationCaseResultStatus.RUNNING
        row.started_at = _now()
        row.lease_owner = owner
        row.lease_generation = generation
        await session.commit()
        return row

    async def complete_case(
        self,
        session: AsyncSession,
        *,
        case_id: UUID,
        observation: CaseExecutionObservation,
        run_id: UUID | None = None,
        owner: str | None = None,
        generation: int | None = None,
    ) -> bool:
        settled = await self._settle_case(
            session,
            case_id=case_id,
            observation=observation,
            run_id=run_id,
            owner=owner,
            generation=generation,
        )
        await session.commit()
        return settled

    @staticmethod
    async def _price_case(
        session: AsyncSession,
        *,
        case_id: UUID,
        observation: CaseExecutionObservation,
    ) -> CaseExecutionObservation:
        """Price original evidence once, independently of the terminal case status."""
        variant_id = await session.scalar(
            select(EvaluationExperimentCaseResult.experiment_variant_id).where(
                EvaluationExperimentCaseResult.id == case_id
            )
        )
        variant = await session.scalar(
            select(EvaluationExperimentVariant).where(EvaluationExperimentVariant.id == variant_id)
        )
        pricing_status = "PRICING_BINDING_MISSING"
        cost_amount = None
        cost_currency = None
        native_subtotals: dict[str, str] = {}
        if variant is not None:
            try:
                version = await session.scalar(
                    select(AgentVersion).where(
                        AgentVersion.workspace_id == variant.workspace_id,
                        AgentVersion.id == variant.agent_version_id,
                    )
                )
                if version is None:
                    raise PricingChainError("The frozen AgentVersion is missing.")
                parsed = parse_frozen_agent_spec(
                    version.resolved_spec,
                    workspace_id=variant.workspace_id,
                )
                snapshot_ids = pricing_snapshot_ids_from_metadata(
                    variant.variant_metadata,
                    model_count=len(parsed.model_plan.chain),
                    primary_snapshot_id=variant.pricing_snapshot_id,
                )
                snapshots = await load_pricing_snapshots(
                    session,
                    workspace_id=variant.workspace_id,
                    snapshot_ids=snapshot_ids,
                )
                validate_frozen_pricing_chain(
                    variant.variant_metadata,
                    parsed.model_plan,
                    snapshots,
                    primary_snapshot_id=variant.pricing_snapshot_id,
                    primary_snapshot_hash=variant.pricing_snapshot_hash,
                )

                computation = resolve_case_pricing(
                    model_plan=parsed.model_plan,
                    snapshots=snapshots,
                    model_attempts=tuple(
                        _model_attempt(attempt) for attempt in observation.model_attempts
                    ),
                    model_attempts_complete=observation.model_attempts_complete,
                    aggregate_billing_complete=observation.aggregate_billing_complete,
                    input_tokens=observation.input_tokens,
                    output_tokens=observation.output_tokens,
                    cached_tokens=observation.cached_tokens,
                )
                pricing_status = computation.unavailable_reason or "KNOWN"
                cost_amount = computation.amount
                cost_currency = computation.currency
                native_subtotals = {
                    code: str(amount) for code, amount in computation.native_subtotals
                }
            except (AgentHubError, PricingChainError, TypeError, ValueError):
                pricing_status = "PRICING_CHAIN_UNAVAILABLE"

        observation = combined_case_billing(
            observation, cost_amount=cost_amount, cost_currency=cost_currency
        )
        if pricing_status == "KNOWN" and observation.cost_amount is None:
            pricing_status = "INTERACTIVE_LAYER2_COST_UNAVAILABLE"
        observation = combined_simulator_billing(observation)
        if pricing_status == "KNOWN" and observation.cost_amount is None:
            pricing_status = "INTERACTIVE_SIMULATOR_COST_UNAVAILABLE"
        from packages.evaluation.judge_billing import combine_judge_billing

        observation = combine_judge_billing(observation)
        if "judge_billing" in observation.observation.get("recovery_missing_fields", ()):
            observation = replace(observation, cost_amount=None, cost_currency=None)
        if pricing_status == "KNOWN" and observation.cost_amount is None:
            pricing_status = "JUDGE_COST_UNAVAILABLE"
        observation_projection = {
            **observation.observation,
            # Keep the native agent component beside the original judge,
            # simulator and slot receipts even if no scalar sum is meaningful.
            "agent_billing": {
                "cost_amount": str(cost_amount) if cost_amount is not None else None,
                "cost_currency": cost_currency,
                "native_subtotals": native_subtotals,
            },
            "model_attempts": [
                _safe_model_attempt_projection(attempt) for attempt in observation.model_attempts
            ],
            "model_attempt_collection_complete": observation.model_attempts_complete,
            "aggregate_billing_complete": observation.aggregate_billing_complete,
            "aggregate_tokens_complete": (
                observation.total_tokens is not None
                and (
                    observation.aggregate_tokens_complete
                    if observation.aggregate_tokens_complete is not None
                    else observation.aggregate_billing_complete
                )
            ),
            "cost_status": pricing_status,
        }
        return replace(observation, observation=observation_projection)

    @staticmethod
    async def _settle_case(
        session: AsyncSession,
        *,
        case_id: UUID,
        observation: CaseExecutionObservation,
        run_id: UUID | None = None,
        owner: str | None = None,
        generation: int | None = None,
    ) -> bool:
        """Caller holds the run and case locks or supplies a live lease fence."""
        observation = await ExperimentRunner._price_case(
            session, case_id=case_id, observation=observation
        )
        predicates = [
            EvaluationExperimentCaseResult.id == case_id,
            EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
        ]
        if run_id is not None:
            terminal_runtime = (
                observation.observation.get("driver_kind") == "runtime"
                and observation.observation.get("observed_agent_status") in _TERMINAL_AGENT_STATUSES
            )
            predicates.extend(
                [
                    EvaluationExperimentCaseResult.experiment_run_id == run_id,
                    EvaluationExperimentCaseResult.lease_owner == owner,
                    EvaluationExperimentCaseResult.lease_generation == generation,
                    _current_run_fence(
                        run_id,
                        owner,
                        generation,
                        settling_agent_run_id=observation.agent_run_id
                        if terminal_runtime
                        else None,
                    ),
                ]
            )
        result = await session.execute(
            update(EvaluationExperimentCaseResult)
            .where(*predicates)
            .values(
                status=EvaluationCaseResultStatus.SUCCEEDED,
                agent_run_id=observation.agent_run_id,
                latency_ms=observation.latency_ms,
                input_tokens=observation.input_tokens,
                output_tokens=observation.output_tokens,
                total_tokens=observation.total_tokens,
                cached_tokens=observation.cached_tokens,
                cost_amount=observation.cost_amount,
                cost_currency=observation.cost_currency,
                failure_code=None,
                safe_failure_message=None,
                observed_agent_status=observation.observation.get("observed_agent_status")
                or observation.observation.get("status"),
                observed_agent_failure_code=observation.observation.get(
                    "observed_agent_failure_code"
                )
                or observation.failure_code,
                observation=observation.observation,
                completed_at=_now(),
            )
        )
        return result.rowcount == 1

    async def fail_case(
        self,
        session: AsyncSession,
        *,
        case_id: UUID,
        failure_code: str,
        safe_message: str,
        run_id: UUID | None = None,
        owner: str | None = None,
        generation: int | None = None,
    ) -> bool:
        predicates = [
            EvaluationExperimentCaseResult.id == case_id,
            EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
        ]
        if run_id is not None:
            predicates.extend(
                [
                    EvaluationExperimentCaseResult.experiment_run_id == run_id,
                    EvaluationExperimentCaseResult.lease_owner == owner,
                    EvaluationExperimentCaseResult.lease_generation == generation,
                    _current_run_fence(run_id, owner, generation),
                ]
            )
        result = await session.execute(
            update(EvaluationExperimentCaseResult)
            .where(*predicates)
            .values(
                status=EvaluationCaseResultStatus.FAILED,
                failure_code=failure_code,
                safe_failure_message=safe_message,
                completed_at=_now(),
            )
        )
        await session.commit()
        return result.rowcount == 1

    async def progress(self, session: AsyncSession, *, run_id: UUID) -> RunProgress:
        rows = await session.execute(
            select(EvaluationExperimentCaseResult.status, func.count())
            .where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
            .group_by(EvaluationExperimentCaseResult.status)
        )
        counts = {str(status): int(count) for status, count in rows}
        return RunProgress(
            total=sum(counts.values()),
            pending=counts.get(EvaluationCaseResultStatus.PENDING, 0),
            running=counts.get(EvaluationCaseResultStatus.RUNNING, 0),
            completed=counts.get(EvaluationCaseResultStatus.SUCCEEDED, 0),
            failed=counts.get(EvaluationCaseResultStatus.FAILED, 0),
            cancelled=counts.get(EvaluationCaseResultStatus.CANCELLED, 0),
        )

    async def _run_usage(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        case_id: UUID | None = None,
        currencies: set[str] | None = None,
        check_reservations: bool = False,
    ) -> tuple[Decimal | None, int | None]:
        # Seed once after recovery. Subsequent reads are by primary key and use
        # committed pricing, including failed attempts, never driver estimates.
        case = EvaluationExperimentCaseResult
        query = select(
            case.cost_amount,
            case.cost_currency,
            case.total_tokens,
            func.coalesce(
                case.observation["aggregate_tokens_complete"].as_boolean(),
                case.observation["aggregate_billing_complete"].as_boolean(),
            ),
        ).where(
            case.experiment_run_id == run_id,
            case.status.in_(
                (EvaluationCaseResultStatus.SUCCEEDED, EvaluationCaseResultStatus.FAILED)
            ),
        )
        if case_id is not None:
            query = query.where(case.id == case_id)
        if check_reservations:
            from packages.evaluation.case_budget_models import CaseBudgetAccount

            # A quote cannot release an unsettled hold. Use the larger measure
            # for admission only, leaving the reported frozen price untouched.
            account = CaseBudgetAccount
            query = query.outerjoin(
                account,
                and_(account.workspace_id == case.workspace_id, account.case_id == case.id),
            ).add_columns(account.reserved_amount + account.settled_amount)
        rows = await session.execute(query)
        cost: Decimal | None = Decimal(0)
        tokens: int | None = 0
        found = False
        if currencies is None:
            currencies = set()
        for amount, currency, count, complete, *holds in rows:
            if (
                isinstance(currency, str)
                and len(currency) == 3
                and currency.isascii()
                and currency.isalpha()
            ):
                currencies.add(currency.upper())
            else:
                cost = None
            if len(currencies) > 1:
                cost = None
            found = True
            if amount is None or not Decimal(amount).is_finite() or amount < 0:
                cost = None
            elif cost is not None:
                occupied = holds[0] if holds else None
                cost += max(amount, occupied) if occupied is not None else amount
            if complete is False or count is None or count < 0:
                tokens = None
            elif tokens is not None:
                tokens += count
        if case_id is not None and not found:
            return None, None
        return cost, tokens

    @staticmethod
    def _budget_reason(
        policy: _RunExecutionPolicy,
        *,
        started_at: datetime | None,
        cost: Decimal | None,
        tokens: int | None,
        now: datetime,
    ) -> str | None:
        if policy.max_cost_amount is not None and cost is None:
            return "EVALUATION_RUN_COST_UNKNOWN"
        if policy.max_tokens is not None and tokens is None:
            return "EVALUATION_RUN_TOKENS_UNKNOWN"
        if (
            policy.max_cost_amount is not None
            and cost is not None
            and cost >= policy.max_cost_amount
        ):
            return "EVALUATION_RUN_MAX_COST_AMOUNT"
        if policy.max_tokens is not None and tokens is not None and tokens >= policy.max_tokens:
            return "EVALUATION_RUN_MAX_TOKENS"
        if policy.max_wall_seconds is not None and started_at is not None:
            normalized_started_at = (
                started_at.replace(tzinfo=UTC) if started_at.tzinfo is None else started_at
            )
            if (now - normalized_started_at).total_seconds() >= policy.max_wall_seconds:
                return "EVALUATION_RUN_MAX_WALL_SECONDS"
        return None

    async def execute(self, *, run_id: UUID, owner: str, settings: Settings) -> None:
        async with self.session_factory() as session:
            initial = await session.scalar(
                select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run_id)
            )
        if (
            initial is None
            or getattr(initial, "external_execution", None) is not None
            or initial.status
            in {
                EvaluationExperimentRunStatus.CANCELLED,
                EvaluationExperimentRunStatus.FAILED,
                EvaluationExperimentRunStatus.SUCCEEDED,
            }
        ):
            return
        async with self.session_factory() as session:
            await self.prepare_run(session, run_id=run_id)
        async with self.session_factory() as session:
            if not await self.claim_run(
                session,
                run_id=run_id,
                owner=owner,
                lease_seconds=settings.evaluation_runner_lease_seconds,
            ):
                return
        async with self.session_factory() as session:
            claimed_run = await session.scalar(
                select(EvaluationExperimentRun).where(
                    EvaluationExperimentRun.id == run_id,
                    EvaluationExperimentRun.lease_owner == owner,
                    EvaluationExperimentRun.status.in_(
                        (
                            EvaluationExperimentRunStatus.RUNNING,
                            EvaluationExperimentRunStatus.CANCEL_REQUESTED,
                        )
                    ),
                    EvaluationExperimentRun.lease_expires_at > _now(),
                )
            )
            if claimed_run is None:
                return
            generation = claimed_run.lease_generation
            if claimed_run.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
                await self._finish_run(session, run_id=run_id, owner=owner, generation=generation)
                return
        fence = dict(run_id=run_id, owner=owner, generation=generation)
        failure = None
        preflight_rejected = False
        run_span = None
        try:
            message = "The evaluation run stopped at its execution limit."
            try:
                async with self.session_factory() as session:
                    cost_plan = await self._validate_execution_plan(session, run_id=run_id)
            except AgentHubError as error:
                preflight_rejected = True
                failure = error.code
                message = (
                    error.message
                    if error.code == "INTERACTIVE_COST_RESERVATION_UNAVAILABLE"
                    else "The frozen evaluation plan failed reproducibility validation."
                )
            else:
                # Recovery can settle observations and must use the frozen build too.
                async with self.session_factory() as session:
                    await self.recover_inflight_cases(session, **fence)
                run_span = await _safe_start_span(
                    self.trace_sink,
                    "evaluation.experiment.run",
                    {
                        "workspace_id": str(claimed_run.workspace_id),
                        "experiment_id": str(claimed_run.experiment_id),
                        "run_id": str(run_id),
                        "attempt_count": claimed_run.attempt_count,
                    },
                )
                try:
                    policy = _parse_run_execution_policy(
                        claimed_run.budget_policy, settings=settings
                    )
                    if isinstance(cost_plan, _CostPlan):
                        policy = replace(
                            policy,
                            max_cost_currency=cost_plan.currency,
                            interactive_caps=cost_plan.interactive_caps,
                        )
                    elif (
                        policy.max_cost_amount is not None
                        and (claimed_run.budget_policy or {}).get("max_cost_amount") is None
                    ):
                        raise ValueError("A runner cost ceiling requires frozen pricing.")
                except ValueError as error:
                    failure = "EVALUATION_BUDGET_POLICY_INVALID"
                    message = str(error)
                else:
                    failure = await self._dispatch(claimed_run, policy, settings)
                    if failure == "EVALUATION_LEASE_LOST":
                        message = "The evaluation worker could not confirm ownership."
            async with self.session_factory() as session:
                if failure and failure != "EVALUATION_CANCEL_REQUESTED":
                    if await self._fail_run(
                        session,
                        **fence,
                        failure_code=failure,
                        safe_message=message,
                        preflight_rejected=preflight_rejected,
                    ):
                        return
                # Cancellation can win the race with a budget or heartbeat failure.
                await self._finish_run(session, **fence)
        except BaseException:
            failure = "EVALUATION_EXECUTION_INTERRUPTED"
            try:
                async with self.session_factory() as session:
                    if not await self._fail_run(
                        session,
                        **fence,
                        failure_code=failure,
                        safe_message="The evaluation worker was interrupted.",
                    ):
                        await self._finish_run(session, **fence)
            except Exception:
                logger.warning("evaluation_cleanup_unavailable", extra={"run_id": str(run_id)})
            raise
        finally:
            await _safe_end_span(
                run_span,
                {"status": failure or "finished"},
                status="error" if failure else "ok",
                failure_code=failure,
            )

    async def _dispatch(
        self, run: EvaluationExperimentRun, policy: _RunExecutionPolicy, settings: Settings
    ) -> str | None:
        fence = dict(run_id=run.id, owner=run.lease_owner, generation=run.lease_generation)
        metered = policy.max_cost_amount is not None or policy.max_tokens is not None
        # No trustworthy per-case upper bound exists. Never speculate against
        # the same remaining balance from two different workers.
        concurrency = 1 if metered else policy.max_concurrency
        started = run.started_at or _now()
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        remaining = None
        if policy.max_wall_seconds is not None:
            remaining = max(0.0, policy.max_wall_seconds - (_now() - started).total_seconds())
        run_stopped = asyncio.Event()
        wall_deadline = (
            asyncio.get_running_loop().time() + remaining if remaining is not None else None
        )

        async def watch() -> str:
            while True:
                await asyncio.sleep(min(1.0, settings.evaluation_runner_heartbeat_seconds))
                async with self.session_factory() as session:
                    current = await session.scalar(
                        select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run.id)
                    )
                    if (
                        current is None
                        or current.lease_owner != run.lease_owner
                        or current.lease_generation != run.lease_generation
                        or current.lease_expires_at is None
                        or current.lease_expires_at <= _now()
                    ):
                        return "EVALUATION_LEASE_LOST"
                    if current.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
                        return "EVALUATION_CANCEL_REQUESTED"
                    if current.status != EvaluationExperimentRunStatus.RUNNING:
                        return "EVALUATION_LEASE_LOST"

        async def worker() -> str | None:
            cost, tokens = Decimal(0), 0
            currencies = {policy.max_cost_currency} if policy.max_cost_currency else set()
            if metered:
                async with self.session_factory() as session:
                    cost, tokens = await self._run_usage(
                        session,
                        run_id=run.id,
                        currencies=currencies,
                        check_reservations=bool(policy.interactive_caps),
                    )
            while True:
                if run_stopped.is_set():
                    return "EVALUATION_LEASE_LOST"
                reason = self._budget_reason(
                    policy, started_at=started, cost=cost, tokens=tokens, now=_now()
                )
                if reason:
                    return reason
                async with self.session_factory() as session:
                    case = await self.claim_case(session, **fence, _policy=policy)
                    if case is None:
                        counts = await self.progress(session, run_id=run.id)
                        if not counts.pending:
                            return None
                if case is None:
                    await asyncio.sleep(0.05)
                    continue
                if policy.interactive_caps and not _case_fits(policy, case.dataset_item_id, cost):
                    return "EVALUATION_RUN_MAX_COST_AMOUNT"
                try:
                    result = await self._timed_case(
                        run,
                        case,
                        policy.case_timeout_seconds,
                        run_stopped=run_stopped,
                        wall_deadline=wall_deadline,
                    )
                except _FenceLost:
                    return "EVALUATION_LEASE_LOST"
                except _DriverStuck:
                    return "EVALUATION_CASE_TIMEOUT"
                except Exception as exc:
                    code = (
                        "EVALUATION_CASE_TIMEOUT"
                        if isinstance(exc, TimeoutError)
                        else getattr(exc, "code", None) or "EVALUATION_CASE_FAILED"
                    )
                    async with self.session_factory() as session:
                        written = await self.fail_case(
                            session,
                            **fence,
                            case_id=case.id,
                            failure_code=code,
                            safe_message="The evaluation case exceeded its hard timeout."
                            if isinstance(exc, TimeoutError)
                            else "The evaluation case failed.",
                        )
                    if written:
                        # Provider or driver exceptions may embed the full input.
                        logger.warning(
                            "evaluation_case_failed",
                            extra={"run_id": str(run.id), "case_id": str(case.id)},
                        )
                else:
                    async with self.session_factory() as session:
                        written = await self.complete_case(
                            session, **fence, case_id=case.id, observation=result
                        )
                if not written:
                    return "EVALUATION_LEASE_LOST"
                if metered:
                    async with self.session_factory() as session:
                        amount, count = await self._run_usage(
                            session,
                            run_id=run.id,
                            case_id=case.id,
                            currencies=currencies,
                            check_reservations=bool(policy.interactive_caps),
                        )
                    cost = None if cost is None or amount is None else cost + amount
                    tokens = None if tokens is None or count is None else tokens + count

        monitors = [
            asyncio.create_task(watch()),
            asyncio.create_task(self._heartbeat_loop(**fence, settings=settings)),
        ]
        if remaining is not None:
            monitors.append(
                asyncio.create_task(
                    asyncio.sleep(remaining, result="EVALUATION_RUN_MAX_WALL_SECONDS")
                )
            )
        workers = [asyncio.create_task(worker()) for _ in range(concurrency)]
        tasks = monitors + workers
        pending = set(tasks)
        try:
            while pending.intersection(workers):
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in tasks:
                    if task in done:
                        reason = task.result()
                        if reason:
                            return reason
            return None
        finally:
            run_stopped.set()
            for task in tasks:
                if not task.done():
                    _stop_task(task)
                else:
                    _discard_driver(task)
            await asyncio.wait(tasks, timeout=0.1)

    async def _timed_case(
        self,
        run,
        case,
        timeout: float | None,
        *,
        run_stopped: asyncio.Event | None = None,
        wall_deadline: float | None = None,
    ) -> CaseExecutionObservation:
        # Only the supervising worker may publish a result. A driver swallowing
        # cancellation must neither block shutdown nor continue from prepare.
        if timeout == 0:
            raise TimeoutError
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        case_deadline = loop.time() + timeout if timeout is not None else None
        deadline = case_deadline
        if wall_deadline is not None:
            deadline = min(deadline, wall_deadline) if deadline is not None else wall_deadline

        async def active() -> bool:
            async with self.session_factory() as session:
                return await self._active_case(session, run, case) is not None

        fence = DispatchFence(active, stopped, deadline, run_stopped)
        if not fence.live():
            raise TimeoutError
        with bind_dispatch_fence(fence):
            task = asyncio.create_task(self._drive_case(run, case, stopped))
        try:
            # asyncio may wake a timer one clock tick early. Always recheck the
            # original case deadline; the run monitor owns wall-limit cancellation.
            while not task.done():
                remaining = case_deadline - loop.time() if case_deadline is not None else None
                if remaining is not None and remaining <= 0:
                    break
                await asyncio.wait({task}, timeout=remaining)
            if task.done():
                if fence.lost:
                    raise _FenceLost
                if not fence.live():
                    raise TimeoutError
                if task.cancelled():
                    raise RuntimeError("Driver cancelled itself")
                return task.result()
        finally:
            stopped.set()
            if not task.done():
                _stop_task(task)
                await asyncio.wait({task}, timeout=0.05)
            else:
                _discard_driver(task)
        if not task.done():
            # Do not refill this slot while uncooperative work is outstanding.
            raise _DriverStuck
        raise TimeoutError

    @staticmethod
    async def _active_case(
        session: AsyncSession, run: EvaluationExperimentRun, case: EvaluationExperimentCaseResult
    ) -> UUID | None:
        return await session.scalar(
            select(EvaluationExperimentCaseResult.id).where(
                EvaluationExperimentCaseResult.id == case.id,
                EvaluationExperimentCaseResult.experiment_run_id == run.id,
                EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
                EvaluationExperimentCaseResult.lease_owner == run.lease_owner,
                EvaluationExperimentCaseResult.lease_generation == run.lease_generation,
                _current_run_fence(run.id, run.lease_owner, run.lease_generation),
            )
        )

    async def _drive_case(self, run, case, stopped: asyncio.Event) -> CaseExecutionObservation:
        async with self.session_factory() as session:
            variant = await session.scalar(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.workspace_id == run.workspace_id,
                    EvaluationExperimentVariant.id == case.experiment_variant_id,
                )
            )
            item = await session.scalar(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == run.workspace_id,
                    EvaluationDatasetItem.id == case.dataset_item_id,
                )
            )
            if await self._active_case(session, run, case) is None:
                raise _FenceLost
        if variant is None or item is None:
            raise AgentHubError(
                "EVALUATION_PLAN_INVALID", "The persisted evaluation plan is invalid.", 409
            )
        expected = getattr(item, "expected", None) or {}
        bound_case = "execution_contract" in expected or (
            getattr(item, "category", None) == "KNOWLEDGE_QA"
            and expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1
        )
        if bound_case and (
            item.dataset_version_id != run.dataset_version_id
            or item.split != run.split
            or variant.experiment_id != run.experiment_id
        ):
            raise AgentHubError(
                "EVALUATION_PLAN_INVALID", "Case outside its frozen split or experiment.", 409
            )
        if stopped.is_set():
            raise _FenceLost
        prepared = await self._prepare_driver(
            run=run,
            variant=variant,
            item=item,
            case_identity=CaseExecutionIdentity(
                workspace_id=run.workspace_id,
                run_id=run.id,
                case_id=case.id,
                variant_id=variant.id,
                item_id=item.id,
                repetition_index=case.repetition_index,
                owner=run.lease_owner,
                generation=run.lease_generation,
            ),
        )
        if stopped.is_set():
            raise _FenceLost
        if prepared.agent_run_id is not None:
            async with self.session_factory() as session:
                linked = await self.bind_case_agent_run(
                    session,
                    case_id=case.id,
                    run_id=run.id,
                    agent_run_id=prepared.agent_run_id,
                    owner=run.lease_owner,
                    generation=run.lease_generation,
                    preparation_observation=prepared.preparation_observation,
                )
            if not linked:
                raise _FenceLost
        span = await _safe_start_span(
            self.trace_sink,
            "evaluation.case",
            {
                "workspace_id": str(run.workspace_id),
                "run_id": str(run.id),
                "case_id": str(case.id),
                "variant_id": str(variant.id),
                "dataset_item_id": str(item.id),
                "category": str(item.category),
            },
        )
        try:
            if stopped.is_set():
                raise _FenceLost
            # Preparation may have outlived the lease or a cancellation request.
            async with self.session_factory() as session:
                active = await self._active_case(session, run, case)
                if active is not None and getattr(run, "profile_version_id", None):
                    from packages.evaluation.scoring.service import recheck_strict_run

                    await recheck_strict_run(session, run)
            if active is None or stopped.is_set():
                raise _FenceLost
            result = await prepared.execute()
        except BaseException as error:
            code = (
                "EVALUATION_EXECUTION_INTERRUPTED"
                if isinstance(error, asyncio.CancelledError)
                else "EVALUATION_CASE_FAILED"
            )
            await _safe_end_span(
                span, {"status": "FAILED", "failure_code": code}, status="error", failure_code=code
            )
            raise
        await _safe_end_span(
            span,
            {
                "status": "SUCCEEDED",
                "latency_ms": result.latency_ms,
                "observed_agent_status": result.observation.get("observed_agent_status"),
                "observed_agent_failure_code": result.observation.get(
                    "observed_agent_failure_code"
                ),
            },
            status="ok",
            failure_code=None,
        )
        return result

    async def _prepare_driver(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
        case_identity: CaseExecutionIdentity | None = None,
    ) -> PreparedCaseExecution:
        prepare = getattr(self.driver, "prepare", None)
        if prepare is not None:
            if "case_identity" in inspect.signature(prepare).parameters:
                return await prepare(
                    run=run, variant=variant, item=item, case_identity=case_identity
                )
            return await prepare(run=run, variant=variant, item=item)
        execute = self.driver.execute
        parameters = inspect.signature(execute).parameters
        if "session" in parameters:
            return PreparedCaseExecution(
                agent_run_id=None,
                execute=lambda: execute(None, run=run, variant=variant, item=item),
            )
        return PreparedCaseExecution(
            agent_run_id=None,
            execute=lambda: execute(run=run, variant=variant, item=item),
        )

    async def _renew(
        self, *, run_id: UUID, owner: str, generation: int, lease_seconds: int
    ) -> bool:
        """Retry only the fenced lease write, with a fresh transaction each time."""
        if not owner or generation is None:
            return False

        async def attempt() -> bool:
            run = EvaluationExperimentRun
            async with self.session_factory() as session:
                # Sample the clock in heartbeat only after checkout and the row
                # lock. Waiting for either must not revive an expired lease.
                locked = await session.scalar(
                    select(run.id)
                    .where(
                        run.id == run_id,
                        run.status == EvaluationExperimentRunStatus.RUNNING,
                        run.lease_owner == owner,
                        run.lease_generation == generation,
                    )
                    .with_for_update()
                )
                if locked is None:
                    return False
                return await self.heartbeat(
                    session,
                    run_id=run_id,
                    owner=owner,
                    generation=generation,
                    lease_seconds=lease_seconds,
                )

        try:
            return await attempt()
        except (SQLAlchemyError, OSError) as error:
            transient = isinstance(
                error, (PoolTimeout, OperationalError, DisconnectionError, OSError)
            )
            if not transient and not (
                isinstance(error, DBAPIError) and error.connection_invalidated
            ):
                raise
        await asyncio.sleep(0.1)
        return await attempt()

    async def _heartbeat_loop(
        self,
        *,
        run_id: UUID,
        owner: str,
        generation: int,
        settings: Settings,
        execution_task: asyncio.Task | None = None,
    ) -> str:
        interval = settings.evaluation_runner_heartbeat_seconds
        lease = settings.evaluation_runner_lease_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                # Both attempts and the backoff share the same deadline.
                async with asyncio.timeout(min(10, lease - interval)):
                    if await self._renew(
                        run_id=run_id, owner=owner, generation=generation, lease_seconds=lease
                    ):
                        continue
            except (SQLAlchemyError, OSError):
                logger.warning("evaluation_heartbeat_unavailable", extra={"run_id": str(run_id)})
            if execution_task is not None and execution_task is not asyncio.current_task():
                execution_task.cancel()
            return "EVALUATION_LEASE_LOST"

    async def _validate_execution_plan(
        self, session: AsyncSession, *, run_id: UUID
    ) -> _CostPlan | None:
        run = await session.scalar(
            select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run_id)
        )
        if run is None:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The evaluation run was not found.",
                409,
            )
        worker_sha = await asyncio.to_thread(self.build_identity_provider.get_build_sha)
        if not worker_sha:
            raise AgentHubError(
                "EXPERIMENT_BUILD_ID_UNKNOWN",
                "The evaluation worker build identity is unavailable.",
                409,
            )
        experiment = await session.scalar(
            select(EvaluationExperiment).where(
                EvaluationExperiment.workspace_id == run.workspace_id,
                EvaluationExperiment.id == run.experiment_id,
            )
        )
        dataset_version = await session.scalar(
            select(EvaluationDatasetVersion).where(
                EvaluationDatasetVersion.workspace_id == run.workspace_id,
                EvaluationDatasetVersion.id == run.dataset_version_id,
            )
        )
        if (
            experiment is None
            or experiment.status != "READY"
            or not experiment.spec_json
            or experiment.spec_hash is None
            or experiment.spec_hash != run.experiment_spec_hash
            or experiment_spec_hash(experiment.spec_json) != run.experiment_spec_hash
            or dataset_version is None
            or dataset_version.status != EvaluationDatasetVersionStatus.PUBLISHED
            or dataset_version.schema_version != experiment.dataset_schema_version
            or dataset_version.content_hash != run.dataset_hash
            or dataset_version.id != experiment.dataset_version_id
            or experiment.dataset_content_hash != run.dataset_hash
            or experiment.split != run.split
            or experiment.purpose != run.purpose
            or experiment.repetitions != run.repetitions
            or experiment.build_sha != run.git_commit
            or worker_sha != run.git_commit
        ):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The persisted experiment run no longer matches its frozen definition.",
                409,
            )
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.workspace_id == run.workspace_id,
                    EvaluationExperimentVariant.experiment_id == run.experiment_id,
                )
            )
        )
        from packages.evaluation.experiments import (
            ExperimentService,
            verify_split_scorer_bindings,
        )

        currency = await ExperimentService().verify_ready_bindings(
            session, experiment, variants=variants, run=run
        )
        await verify_case_order(session, experiment, variants)
        await verify_split_scorer_bindings(session, experiment)
        for variant in variants:
            await self._validate_variant(session, run.workspace_id, variant)
        if run.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
            # Settlement needs frozen identities, but never admits another dispatch.
            return
        interactive_items = list(
            await session.scalars(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == run.workspace_id,
                    EvaluationDatasetItem.dataset_version_id == run.dataset_version_id,
                    EvaluationDatasetItem.split == run.split,
                    EvaluationDatasetItem.category == "INTERACTIVE",
                )
            )
        )
        from packages.model_gateway.pilot_budget_models import SupportPilotBudget

        pilot = await session.get(SupportPilotBudget, run.workspace_id)
        if pilot is not None:
            await ExperimentService.check_support_pilot_plan(session, experiment)
        capped_items = [item for item in interactive_items if "max_cost_cny" in item.input]
        if (
            currency is not None
            and interactive_items
            and (currency != "CNY" or len(capped_items) != len(interactive_items))
        ):
            raise reservation_unavailable("INTERACTIVE_COST_CAP_REQUIRED")
        caps: dict[UUID, Decimal] = {}
        preflight = getattr(self.driver, "preflight_case_budget", None)
        if capped_items and preflight is None:
            raise reservation_unavailable()
        for variant in variants:
            for item in capped_items:
                attested = await preflight(
                    session,
                    variant=variant,
                    item=item,
                    evaluator_manifest=experiment.evaluator_manifest,
                )
                if pilot is not None and attested.proof.identity != pilot.attestation_id:
                    raise reservation_unavailable("SUPPORT_PILOT_PRICE_MISMATCH")
                if currency is not None:
                    if attested.limit > Decimal(str(run.budget_policy["max_cost_amount"])):
                        raise reservation_unavailable("CASE_EXCEEDS_RUN_CEILING")
                    caps[item.id] = max(attested.limit, caps.get(item.id, Decimal(0)))
        return _CostPlan(currency, caps) if currency is not None else None

    async def _validate_variant(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        variant: EvaluationExperimentVariant,
    ) -> None:
        from packages.agent_runtime.models import AgentVersion

        version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.id == variant.agent_version_id,
            )
        )
        pricing = await session.scalar(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == workspace_id,
                PricingSnapshot.id == variant.pricing_snapshot_id,
            )
        )
        if version is None or pricing is None:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "A frozen evaluation dependency is missing.",
                409,
            )
        if canonical_json_hash(version.resolved_spec) != variant.resolved_spec_hash:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The AgentVersion hash no longer matches the variant.",
                409,
            )
        try:
            parsed = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace_id)
        except AgentHubError as exc:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The frozen AgentVersion is invalid.",
                409,
            ) from exc
        try:
            snapshot_ids = pricing_snapshot_ids_from_metadata(
                variant.variant_metadata,
                model_count=len(parsed.model_plan.chain),
                primary_snapshot_id=variant.pricing_snapshot_id,
            )
            pricing_snapshots = await load_pricing_snapshots(
                session,
                workspace_id=workspace_id,
                snapshot_ids=snapshot_ids,
            )
            validate_frozen_pricing_chain(
                variant.variant_metadata,
                parsed.model_plan,
                pricing_snapshots,
                primary_snapshot_id=variant.pricing_snapshot_id,
                primary_snapshot_hash=variant.pricing_snapshot_hash,
            )
        except (AgentHubError, PricingChainError) as exc:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The frozen pricing chain no longer matches the AgentVersion.",
                409,
            ) from exc
        snapshots = normalize_knowledge_snapshots(variant.effective_knowledge_snapshots)
        for binding in snapshots:
            snapshot = await session.scalar(
                select(KnowledgeSnapshot).where(
                    KnowledgeSnapshot.workspace_id == workspace_id,
                    KnowledgeSnapshot.knowledge_base_id == UUID(binding["knowledge_base_id"]),
                    KnowledgeSnapshot.id == UUID(binding["snapshot_id"]),
                )
            )
            if snapshot is None or snapshot.content_hash != binding["snapshot_content_hash"]:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "A frozen knowledge snapshot changed.",
                    409,
                )
        from packages.evaluation.reproducibility import frozen_variant_projection

        try:
            expected_hash = variant_hash(**frozen_variant_projection(variant))
        except AgentHubError as exc:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The frozen variant projection is invalid.",
                409,
            ) from exc
        if expected_hash != variant.variant_hash:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The frozen variant hash is invalid.",
                409,
            )

    async def _fail_run(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str,
        generation: int,
        failure_code: str,
        safe_message: str,
        preflight_rejected: bool = False,
    ) -> bool:
        now = _now()
        result = await session.execute(
            update(EvaluationExperimentRun)
            .where(
                EvaluationExperimentRun.id == run_id,
                EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING,
                EvaluationExperimentRun.lease_owner == owner,
                EvaluationExperimentRun.lease_generation == generation,
                EvaluationExperimentRun.lease_expires_at.is_not(None),
                EvaluationExperimentRun.lease_expires_at > now,
            )
            .values(
                status=EvaluationExperimentRunStatus.FAILED,
                failure_code=failure_code,
                safe_failure_message=safe_message,
                completed_at=now,
                lease_owner=None,
                lease_expires_at=None,
                heartbeat_at=None,
            )
        )
        if result.rowcount == 1:
            # Parent CAS and all child transitions commit together. Include
            # claims committed before their worker received the result and
            # expired claims if preflight rejected the run before recovery.
            case = EvaluationExperimentCaseResult
            unfinished = _unfinished_cases(run_id, owner, generation)
            if preflight_rejected:
                unfinished = or_(
                    unfinished,
                    and_(
                        case.experiment_run_id == run_id,
                        case.status == EvaluationCaseResultStatus.RUNNING,
                        case.lease_generation < generation,
                    ),
                )
            await session.execute(
                update(case)
                .where(unfinished)
                .values(
                    status=EvaluationCaseResultStatus.FAILED,
                    failure_code=failure_code,
                    safe_failure_message=safe_message,
                    completed_at=_now(),
                )
            )
        await session.commit()
        return result.rowcount == 1

    async def cancel(self, session: AsyncSession, *, run_id: UUID) -> bool:
        _, changed = await request_cancellation(session, run_id=run_id, workspace_id=None)
        await session.commit()
        return changed

    async def _settle_cancelled_links(
        self,
        session: AsyncSession,
        run: EvaluationExperimentRun,
        linked: list[tuple[EvaluationExperimentCaseResult, EvaluationDatasetItem | None]],
        *,
        stale: bool,
    ) -> None:
        """Both callers hold the parent and case locks until cancellation commits."""
        plan_checked = False
        plan_error = None
        for case, item in linked:
            agent_run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == case.workspace_id,
                    AgentRun.id == case.agent_run_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if agent_run is None or (
                agent_run.status != "WAITING_APPROVAL"
                and agent_run.status not in _TERMINAL_AGENT_STATUSES
            ):
                if not stale:
                    # Still in flight at cancellation. The caller cancels these in bulk.
                    continue
                case.safe_failure_message = (
                    "The linked AgentRun remained non-terminal during cancellation."
                )
            else:
                if not plan_checked:
                    try:
                        await self._validate_execution_plan(session, run_id=run.id)
                    except AgentHubError as error:
                        plan_error = error.code
                    plan_checked = True
                if not plan_error and item is not None:
                    projected = await recover_runtime_case(
                        session, run=run, case=case, item=item, agent_run=agent_run
                    )
                    if agent_run.status == "WAITING_APPROVAL" and projected is not None:
                        # Check frozen attribution before mutating the runtime. Only
                        # the terminal boundary can attest to time-bound approval facts.
                        closed = await close_approval_wait(
                            session, run=run, case=case, agent_run=agent_run
                        )
                        projected = (
                            await recover_runtime_case(
                                session, run=run, case=case, item=item, agent_run=agent_run
                            )
                            if closed
                            else None
                        )
                    if projected is not None and await self._settle_case(
                        session, case_id=case.id, observation=projected
                    ):
                        continue
                case.safe_failure_message = "The cancelled execution could not be verified."
            case.status = EvaluationCaseResultStatus.FAILED
            case.failure_code = plan_error or "EVALUATION_CANCEL_RECOVERY_REQUIRED"
            case.completed_at = _now()
        await session.flush()

    async def _finish_run(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        owner: str,
        generation: int | None = None,
    ) -> bool:
        predicates = [
            EvaluationExperimentRun.id == run_id,
            EvaluationExperimentRun.lease_owner == owner,
            EvaluationExperimentRun.lease_expires_at > _now(),
            EvaluationExperimentRun.status.in_(
                (
                    EvaluationExperimentRunStatus.RUNNING,
                    EvaluationExperimentRunStatus.CANCEL_REQUESTED,
                )
            ),
        ]
        if generation is not None:
            predicates.append(EvaluationExperimentRun.lease_generation == generation)
        run = await session.scalar(
            select(EvaluationExperimentRun)
            .where(*predicates)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None:
            return False

        # FOR UPDATE stabilizes ownership, but time keeps advancing while
        # acquiring the parent, case, cleanup and evidence locks.
        expected_generation = run.lease_generation if generation is None else generation

        def still_owned() -> bool:
            return (
                run.lease_owner == owner
                and run.lease_generation == expected_generation
                and run.lease_expires_at is not None
                and run.lease_expires_at > _now()
            )

        if not still_owned():
            await session.rollback()
            return False
        if run.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
            # A cancellation before recovery can still have inflight work
            # from a previous generation. Leave that to stale-run reconciliation.
            case = EvaluationExperimentCaseResult
            foreign = await session.scalar(
                select(case.id)
                .where(
                    case.experiment_run_id == run_id,
                    case.status == EvaluationCaseResultStatus.RUNNING,
                    or_(
                        case.lease_owner.is_distinct_from(owner),
                        case.lease_generation.is_distinct_from(run.lease_generation),
                    ),
                )
                .limit(1)
            )
            if foreign is not None:
                await session.rollback()
                return False
            # The monitor can interrupt the worker between AgentRun commit and
            # complete_case. Lock first so a concurrent settlement wins only once.
            running_ids = await session.execute(
                select(case.id)
                .where(
                    case.experiment_run_id == run_id,
                    case.status == EvaluationCaseResultStatus.RUNNING,
                    case.lease_owner == owner,
                    case.lease_generation == run.lease_generation,
                )
                .with_for_update()
            )
            if not still_owned():
                await session.rollback()
                return False
            linked = []
            for case_id in running_ids.scalars():
                row = await session.get(case, case_id, populate_existing=True)
                if row.workspace_id != run.workspace_id:
                    continue
                item = await session.scalar(
                    select(EvaluationDatasetItem).where(
                        EvaluationDatasetItem.workspace_id == run.workspace_id,
                        EvaluationDatasetItem.id == row.dataset_item_id,
                    )
                )
                if item is not None and item.category == "INTERACTIVE":
                    await _cancel_interactive_case(self.session_factory, session, row)
                    continue
                if row.agent_run_id is None or (
                    item is not None and item.category == "MULTI_STEP" and "scenario" in item.input
                ):
                    continue
                linked.append((row, item))
            if linked:
                await self._settle_cancelled_links(session, run, linked, stale=False)
            await session.execute(
                update(EvaluationExperimentCaseResult)
                .where(_unfinished_cases(run_id, owner, run.lease_generation))
                .values(status=EvaluationCaseResultStatus.CANCELLED, completed_at=_now())
            )
            run.status = EvaluationExperimentRunStatus.CANCELLED
        else:
            counts = await self.progress(session, run_id=run_id)
            if counts.running or counts.pending:
                await session.rollback()
                return False
            run.status = (
                EvaluationExperimentRunStatus.FAILED
                if counts.failed
                else EvaluationExperimentRunStatus.SUCCEEDED
            )
        run.completed_at = _now()
        if run.status in (
            EvaluationExperimentRunStatus.SUCCEEDED,
            EvaluationExperimentRunStatus.FAILED,
        ):
            await self._auto_assess_evidence(session, run)
        # Force pending writes (and any lock waits) before the last time check.
        await session.flush()
        if not still_owned():
            await session.rollback()
            return False
        run.lease_owner = None
        run.lease_expires_at = None
        run.heartbeat_at = None
        await session.commit()
        return True

    async def _auto_assess_evidence(self, session: AsyncSession, run) -> None:
        """Phase 2: auto-derive the evidence assessment for a completed formal run."""
        from sqlalchemy import func as sa_func

        from packages.evaluation.evidence.service import EvidenceService
        from packages.evaluation.evidence.verifier import VERIFIER_VERSION

        planned = int(
            await session.scalar(
                select(sa_func.count())
                .select_from(EvaluationExperimentCaseResult)
                .where(
                    EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                )
            )
            or 0
        )
        await EvidenceService(session).assess_run(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            verifier_version=VERIFIER_VERSION,
            planned=planned,
        )


async def _cancel_interactive_case(
    session_factory: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    case: EvaluationExperimentCaseResult,
) -> None:
    """Retain episode evidence under the caller's parent and case locks."""
    recovered = await InteractiveLifecycle(session_factory).recover_case(
        session, case, cancelled=True
    )
    envelope = recovered.get("envelope")
    if envelope is not None:
        retained = with_cleanup(envelope, recovered["cleanup_status"])
        # Driver estimates are not authoritative, even when present in the envelope.
        retained.update(cost_amount=None, cost_currency=None)
        evidence = observation_from_envelope(retained)
        if (
            evidence.aggregate_tokens_complete is False
            or evidence.observation.get("executed_turn_count") == 0
        ):
            # Incomplete accumulators (including untouched zeros) are not totals.
            evidence = replace(
                evidence,
                input_tokens=None,
                output_tokens=None,
                total_tokens=None,
                cached_tokens=None,
                aggregate_tokens_complete=False,
                aggregate_billing_complete=False,
            )
        priced = await ExperimentRunner._price_case(session, case_id=case.id, observation=evidence)
        case.input_tokens = priced.input_tokens
        case.output_tokens = priced.output_tokens
        case.cached_tokens = priced.cached_tokens
        case.total_tokens = priced.total_tokens
        case.cost_amount = priced.cost_amount
        case.cost_currency = priced.cost_currency
        case.observation = {
            **priced.observation,
            "total_tokens": priced.total_tokens,
            "cost_amount": str(priced.cost_amount) if priced.cost_amount is not None else None,
            "cost_currency": priced.cost_currency,
            "stop_reason": "cancelled",
            "execution_complete": False,
        }
    else:
        case.observation = _interactive_recovery_projection(recovered)
    case.status = EvaluationCaseResultStatus.CANCELLED
    case.failure_code = "EVALUATION_INTERACTIVE_CANCELLED"
    case.safe_failure_message = "The interactive episode was cancelled; cleanup is independent."
    if recovered.get("agent_run_id"):
        case.agent_run_id = UUID(recovered["agent_run_id"])
    case.observed_agent_status = recovered.get("observed_agent_status")
    case.observed_agent_failure_code = recovered.get("observed_agent_failure_code")
    case.completed_at = _now()


async def reconcile_experiment_runs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    queue: Any,
    settings: Settings,
    build_identity_provider: BuildIdentityProvider | None = None,
) -> tuple[UUID, ...]:
    now = _now()
    grace_cutoff = now - timedelta(seconds=settings.evaluation_enqueue_grace_seconds)
    requeued: list[UUID] = []
    # A live worker still owns its in-flight cancellation. Exclude it before
    # LIMIT so a full batch of such jobs cannot starve lost queue messages.
    case = EvaluationExperimentCaseResult
    has_inflight = (
        select(case.id)
        .where(
            case.workspace_id == EvaluationExperimentRun.workspace_id,
            case.experiment_run_id == EvaluationExperimentRun.id,
            case.status == EvaluationCaseResultStatus.RUNNING,
        )
        .exists()
    )
    async with session_factory() as session:
        runs = list(
            await session.scalars(
                select(EvaluationExperimentRun)
                .where(
                    or_(
                        and_(
                            EvaluationExperimentRun.status == EvaluationExperimentRunStatus.QUEUED,
                            EvaluationExperimentRun.created_at <= grace_cutoff,
                        ),
                        and_(
                            EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING,
                            EvaluationExperimentRun.lease_expires_at.is_not(None),
                            EvaluationExperimentRun.lease_expires_at <= now,
                        ),
                        and_(
                            EvaluationExperimentRun.status
                            == EvaluationExperimentRunStatus.CANCEL_REQUESTED,
                            or_(
                                EvaluationExperimentRun.lease_expires_at.is_(None),
                                EvaluationExperimentRun.lease_expires_at <= now,
                                ~has_inflight,
                            ),
                        ),
                    )
                )
                .order_by(EvaluationExperimentRun.created_at, EvaluationExperimentRun.id)
                .limit(settings.evaluation_reconciliation_batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        for run in runs:
            if getattr(run, "external_execution", None) is not None:
                # Expired attestation windows are terminal. Never dispatch a replacement
                # native model call (it could consume a second budget or repeat an action).
                from packages.evaluation.external import close_external

                try:
                    async with session.begin_nested():
                        await close_external(session, run, now=now, expired=True)
                except AgentHubError as exc:
                    if exc.code != "EXTERNAL_EVALUATION_CONFLICT":
                        raise
                    # A corrupt binding must not starve unrelated recoveries. Keep
                    # the original trial records untouched for investigation.
                    run.status = EvaluationExperimentRunStatus.FAILED
                    run.failure_code = "EXTERNAL_BINDING_INVALID"
                    run.completed_at = now
                    run.lease_expires_at = None
                continue
            if run.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
                running_cases = await session.scalar(
                    select(func.count(EvaluationExperimentCaseResult.id)).where(
                        EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                        EvaluationExperimentCaseResult.experiment_run_id == run.id,
                        EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.RUNNING,
                    )
                )
                if running_cases:
                    lease_is_stale = run.lease_expires_at is None or run.lease_expires_at <= now
                    if not lease_is_stale:
                        continue
                    inflight = list(
                        await session.scalars(
                            select(EvaluationExperimentCaseResult)
                            .where(
                                EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                                EvaluationExperimentCaseResult.experiment_run_id == run.id,
                                EvaluationExperimentCaseResult.status
                                == EvaluationCaseResultStatus.RUNNING,
                            )
                            .with_for_update()
                        )
                    )
                    linked = []
                    for case in inflight:
                        item = await session.scalar(
                            select(EvaluationDatasetItem).where(
                                EvaluationDatasetItem.workspace_id == case.workspace_id,
                                EvaluationDatasetItem.id == case.dataset_item_id,
                            )
                        )
                        if item is not None and item.category == "INTERACTIVE":
                            await _cancel_interactive_case(session_factory, session, case)
                            continue
                        if case.agent_run_id is None or (
                            item is not None
                            and item.category == "MULTI_STEP"
                            and "scenario" in item.input
                        ):
                            # The first AgentRun cannot prove a full scripted episode.
                            case.status = EvaluationCaseResultStatus.CANCELLED
                            case.completed_at = now
                        else:
                            linked.append((case, item))
                    if linked:
                        runner = ExperimentRunner(
                            session_factory, build_identity_provider=build_identity_provider
                        )
                        await runner._settle_cancelled_links(session, run, linked, stale=True)
                await session.execute(
                    update(EvaluationExperimentCaseResult)
                    .where(
                        EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                        EvaluationExperimentCaseResult.experiment_run_id == run.id,
                        EvaluationExperimentCaseResult.status == EvaluationCaseResultStatus.PENDING,
                    )
                    .values(
                        status=EvaluationCaseResultStatus.CANCELLED,
                        completed_at=now,
                    )
                )
                run.status = EvaluationExperimentRunStatus.CANCELLED
                run.completed_at = now
                run.lease_owner = None
                run.lease_expires_at = None
                run.heartbeat_at = None
                continue
            run.status = EvaluationExperimentRunStatus.QUEUED
            run.lease_owner = None
            run.lease_expires_at = None
            run.heartbeat_at = None
            requeued.append(run.id)
        await session.commit()
    for run_id in requeued:
        try:
            await queue.enqueue(run_id)
        except Exception:
            logger.warning(
                "evaluation_reconciliation_enqueue_failed", extra={"run_id": str(run_id)}
            )
    await InteractiveLifecycle(session_factory).reconcile_cleanup(
        limit=settings.evaluation_reconciliation_batch_size
    )
    return tuple(requeued)


def _unfinished_cases(run_id: UUID, owner: str, generation: int):
    case = EvaluationExperimentCaseResult
    return and_(
        case.experiment_run_id == run_id,
        or_(
            case.status == EvaluationCaseResultStatus.PENDING,
            and_(
                case.status == EvaluationCaseResultStatus.RUNNING,
                case.lease_owner == owner,
                case.lease_generation == generation,
            ),
        ),
    )


def _current_run_fence(
    run_id: UUID,
    owner: str | None,
    generation: int | None,
    *,
    settling_agent_run_id: UUID | None = None,
):
    allowed = EvaluationExperimentRun.status == EvaluationExperimentRunStatus.RUNNING
    if settling_agent_run_id is not None:
        # Cancellation closes dispatch, but an already linked result may still settle.
        allowed = or_(
            allowed,
            and_(
                EvaluationExperimentRun.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED,
                EvaluationExperimentCaseResult.agent_run_id == settling_agent_run_id,
            ),
        )
    return (
        select(EvaluationExperimentRun.id)
        .where(
            EvaluationExperimentRun.id == run_id,
            EvaluationExperimentRun.lease_owner == owner,
            EvaluationExperimentRun.lease_generation == generation,
            allowed,
            EvaluationExperimentRun.lease_expires_at > _now(),
        )
        .exists()
    )


def _interactive_recovery_projection(recovered: dict[str, Any]) -> dict[str, Any]:
    return {
        "category": "INTERACTIVE",
        "stop_reason": "recovery_required",
        "execution_complete": False,
        "agent_execution_complete": False,
        "environment_lifecycle_status": recovered.get("cleanup_status", "CLEANUP_BLOCKED"),
        "turns": recovered.get("turns", []),
        "interactive_recovery": {
            "reason": recovered.get("reason", "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED"),
            "cleanup_status": recovered.get("cleanup_status", "CLEANUP_BLOCKED"),
        },
    }


__all__ = [
    "AgentRuntimeEvaluationDriver",
    "CaseExecutionDriver",
    "CaseExecutionObservation",
    "DeterministicEvaluationDriver",
    "ExperimentRunner",
    "RunProgress",
    "reconcile_experiment_runs",
]


async def _safe_start_span(
    sink: TraceSink, name: str, attributes: dict[str, Any]
) -> TraceSpan | None:
    try:
        return await sink.start_span(name, attributes)
    except Exception:
        logger.warning("evaluation_trace_start_failed")
        return None


async def _safe_end_span(
    span: TraceSpan | None,
    attributes: dict[str, Any],
    *,
    status: str,
    failure_code: str | None,
) -> None:
    if span is None:
        return
    try:
        await span.end(attributes=attributes, status=status, failure_code=failure_code)
    except Exception:
        logger.warning("evaluation_trace_end_failed")
