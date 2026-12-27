"""Trusted maximum charge per physical dispatch, including all billable overhead."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from uuid import UUID

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.http.quota import (
    ModelLimits,
    QuotaError,
    RedisWorkspaceAdmission,
    RunLimits,
    WorkspaceLease,
    positive,
    workspace,
)
from packages.core.http.quota_policy import WorkspaceQuotaPolicy
from packages.model_gateway.contracts import ModelRequest, ModelStreamEvent
from packages.model_gateway.model_admission import DispatchState, model_admission
from packages.model_gateway.profile_resolution import ResolvedModelProfile
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound, ModelAttemptBudgetError


@dataclass(frozen=True)
class DispatchBound:
    tokens: int
    cost: AttemptCostUpperBound


BoundSource = Callable[
    [
        WorkspaceExecutionContext,
        ResolvedModelProfile,
        ModelRequest,
        str,
        Literal["generate", "stream"],
    ],
    Awaitable[DispatchBound | None],
]


@dataclass(frozen=True)
class WorkspaceModelQuota:
    admission: RedisWorkspaceAdmission
    resolve: BoundSource

    @asynccontextmanager
    async def reserve(
        self,
        context: WorkspaceExecutionContext,
        profile: ResolvedModelProfile,
        request: ModelRequest,
        provider: str,
        operation: Literal["generate", "stream"],
        *,
        dispatch: DispatchState | None = None,
    ) -> AsyncIterator[WorkspaceLease]:
        try:
            if workspace(context) != profile.workspace_id:
                raise QuotaError("WORKSPACE_SCOPE_INVALID")
            limits = self.admission.limits
            bound = await self.resolve(context, profile, request, provider, operation)
            if (
                not isinstance(limits, ModelLimits)
                or not isinstance(bound, DispatchBound)
                or not positive(bound.tokens)
                or bound.tokens < profile.max_tokens
                or not isinstance(bound.cost, AttemptCostUpperBound)
                or bound.cost.currency != limits.currency
                or not -100 <= bound.cost.amount.adjusted() <= 10
            ):
                raise ValueError
            # Round outward independently of the caller's Decimal context.
            n, d = bound.cost.amount.as_integer_ratio()
            micros = (n * 1000000 + d - 1) // d
            if not positive(micros):
                raise ValueError
        except QuotaError as exc:
            raise ModelAttemptBudgetError(exc.code, exc.message) from None
        except Exception:
            raise ModelAttemptBudgetError(
                "WORKSPACE_BOUND_UNAVAILABLE", "Trusted dispatch bound unavailable."
            ) from None

        # Uninstrumented callers retain the original nonrefundable semantics.
        # For gateway calls only a confirmed pre-adapter refusal is refundable.
        state = dispatch if dispatch is not None else DispatchState(started=True)
        try:
            async with model_admission(
                self.admission, context, bound.tokens, micros, state
            ) as slot:
                yield slot
        except QuotaError as exc:
            if dispatch is not None and dispatch.started:
                raise ModelAttemptBudgetError(
                    "UNKNOWN_OUTCOME", "Provider dispatch could not be confirmed."
                ) from None
            raise ModelAttemptBudgetError(exc.code, exc.message) from None


async def leased_events(
    events: AsyncIterator[ModelStreamEvent], slot: WorkspaceLease, timeout: float
) -> AsyncIterator[ModelStreamEvent]:
    """Bind cancellation only to an active pull, never a suspended consumer."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    slot.stream_end = end
    try:
        while True:
            if loop.time() >= end or loop.time() >= slot.deadline:
                raise TimeoutError
            slot.owner = asyncio.current_task()
            try:
                async with asyncio.timeout_at(end):
                    event = await anext(events)
                    slot.check()
            except StopAsyncIteration:
                return
            finally:
                slot.owner = None
            yield event
    finally:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()


class WorkspaceQuotas:
    """One immutable policy set per API lifespan or worker task."""

    def __init__(self, redis, settings):
        self._entries = {}
        self._closed = False
        self._producers = set()
        for policy in settings.workspace_quotas:
            run = RedisWorkspaceAdmission(
                redis,
                RunLimits(policy.run_inflight, policy.run_rpm),
                guarded=policy.guarded,
                lease_ms=settings.workspace_quota_lease_ms,
            )
            model = RedisWorkspaceAdmission(
                redis,
                ModelLimits(
                    policy.model_inflight,
                    policy.model_rpm,
                    policy.model_tpm,
                    policy.daily_micros,
                    policy.monthly_micros,
                    policy.currency,
                    user_rpm=policy.model_user_rpm,
                    user_daily_micros=policy.model_user_daily_micros,
                ),
                guarded=policy.guarded,
                lease_ms=settings.workspace_quota_lease_ms,
            )
            self._entries[policy.workspace_id] = (
                policy.organization_id,
                run,
                WorkspaceModelQuota(model, _price_source(policy)),
            )

    @asynccontextmanager
    async def execution(self, context, run_id):
        owner = asyncio.current_task()
        self._producers.add(owner)
        try:
            async with self.runs(context).admit(context, run_id=run_id):
                yield
        finally:
            self._producers.discard(owner)

    async def aclose(self):
        self._closed = True
        active = self._producers - {asyncio.current_task()}
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        for _, runs, model in self._entries.values():
            await runs.aclose()
            await model.admission.aclose()

    def _entry(self, context):
        if self._closed:
            raise QuotaError()
        entry = self._entries.get(workspace(context))
        if entry is None or entry[0] != UUID(context.organization.organization_id):
            raise QuotaError("WORKSPACE_SCOPE_INVALID")
        return entry

    def runs(self, context: WorkspaceExecutionContext) -> RedisWorkspaceAdmission:
        return self._entry(context)[1]

    def reserve(self, context, profile, request, provider, operation, *, dispatch=None):
        try:
            quota = self._entry(context)[2]
        except QuotaError as exc:
            raise ModelAttemptBudgetError(exc.code, exc.message) from None
        return quota.reserve(context, profile, request, provider, operation, dispatch=dispatch)


def _price_source(policy: WorkspaceQuotaPolicy) -> BoundSource:
    """Operator attests the ceiling for every allowed payload on this exact route."""
    bounds = {(b.profile_id, b.operation, b.request_mode): b for b in policy.bounds}

    async def resolve(context, profile, request, provider, operation):
        b = bounds.get((profile.id, operation, request.request_mode.value))
        if b is None or (
            b.credential_id,
            b.provider,
            b.model,
            b.max_tokens,
            b.max_context_tokens,
            b.temperature,
            b.timeout_seconds,
        ) != (
            profile.provider_credential_id,
            provider,
            profile.model,
            profile.max_tokens,
            profile.capabilities.max_context_tokens,
            profile.temperature,
            profile.timeout_seconds,
        ):
            return None
        return DispatchBound(
            b.tokens,
            AttemptCostUpperBound(
                Decimal(f"{b.cost_micros}e-6"), policy.currency, b.basis_identity
            ),
        )

    return resolve
