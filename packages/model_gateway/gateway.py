"""Gateway orchestration for capability checks, retries, and fallback."""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import aclosing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.execution_context.dispatch import check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.cache_capability import CacheSupport, PromptCacheCapability
from packages.model_gateway.capabilities import (
    effective_capability_requirements,
    validate_capabilities,
)
from packages.model_gateway.circuit_breaker import CircuitAttempt, ModelCircuitBreaker
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelGateway,
    ModelHealthResult,
    ModelHealthStatus,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    has_visible_content,
)
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.egress import ProviderEgressError, normalize_provider_base_url
from packages.model_gateway.errors import (
    MAX_RETRY_AFTER_SECONDS,
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
    ProviderRejection,
    TransportFailure,
    transport_failure_kind,
)
from packages.model_gateway.model_admission import DispatchState
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from packages.model_gateway.policy_snapshot import gateway_snapshot
from packages.model_gateway.profile_resolution import (
    ModelProfileResolver,
    ResolvedModelProfile,
)
from packages.model_gateway.quota import WorkspaceModelQuota, WorkspaceQuotas, leased_events
from packages.model_gateway.registry import ProviderRegistry
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.model_gateway.run_budget_adapter import (
    ModelAttemptBudget,
    ModelAttemptBudgetError,
    ModelAttemptBudgetReservation,
    ModelAttemptKind,
)
from packages.model_gateway.timing import GatewayTiming
from packages.observability.contracts import TraceSink, TraceSpan
from packages.observability.noop import NoopTraceSink, NoopTraceSpan
from packages.observability.timing import timed_span

logger = logging.getLogger(__name__)

_MAX_INVISIBLE_PREFIX = 4096

_rejected_model_responses: ContextVar[list[ModelResponse] | None] = ContextVar(
    "agenthub_rejected_model_responses", default=None
)


@contextmanager
def capture_rejected_model_responses() -> Iterator[list[ModelResponse]]:
    """Collect empty completed attempts alongside the logical call result."""
    responses: list[ModelResponse] = []
    token = _rejected_model_responses.set(responses)
    try:
        yield responses
    finally:
        _rejected_model_responses.reset(token)


class ModelProviderAdapter(Protocol):
    async def complete(
        self,
        profile: ResolvedModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
    ) -> ModelResponse: ...

    def stream(
        self,
        profile: ResolvedModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]: ...

    async def health(
        self,
        profile: ResolvedModelProfile,
        credential: ProviderCredential,
    ) -> None: ...


class _PreparedModelGateway:
    """Detached execution facade holding only frozen identities and secrets.

    Credential/profile resolution is deliberately completed by the owning
    ``ModelGatewayService`` while its short-lived repository session is open.
    Provider completion and streaming then use this detached facade, so an
    AsyncSession is never held across network/model latency.
    """

    def __init__(
        self,
        service: ModelGatewayService,
        plan: ResolvedModelExecutionPlan,
        chain: tuple[ResolvedModelProfile, ...],
        credentials: Mapping[UUID, ProviderCredential],
    ) -> None:
        self.prepare_ms: float | None = None
        self.context_ms: float | None = None
        snapshot = gateway_snapshot(plan)
        self.signature = snapshot["signature"] if snapshot["comparable"] else None
        self._service = service
        self._plan = plan
        self._chain = chain
        self._credentials = credentials

    def set_context_build_ms(self, duration: float) -> None:
        self.context_ms = duration

    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        before_provider_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> ModelResponse:
        del plan
        return await self._service._generate_chain(
            context,
            self._plan.primary.id,
            self._chain,
            replace(request, retry_policy=self._plan.retry_policy),
            credentials=self._credentials,
            prepare_ms=self.prepare_ms,
            context_ms=self.context_ms,
            signature=self.signature,
            before_provider_attempt=before_provider_attempt,
        )

    def stream_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]:
        del plan
        return self._service._stream(
            context,
            self._plan.primary.id,
            replace(request, retry_policy=self._plan.retry_policy),
            prepared=(self._chain, self._credentials),
            prepare_ms=self.prepare_ms,
            context_ms=self.context_ms,
            signature=self.signature,
        )


class ModelGatewayService(ModelGateway):
    """Application-facing gateway with one owner for retry/fallback semantics."""

    def __init__(
        self,
        repository: SqlAlchemyModelGatewayRepository,
        adapter: ModelProviderAdapter,
        trace_sink: TraceSink | None = None,
        attempt_budget: ModelAttemptBudget | None = None,
        circuit_breaker: ModelCircuitBreaker | None = None,
        workspace_quota: WorkspaceModelQuota | WorkspaceQuotas | None = None,
    ) -> None:
        self.repository = repository
        self.resolver = ModelProfileResolver(repository)
        self.adapter = adapter
        self.trace_sink = trace_sink or NoopTraceSink()
        self.attempt_budget = attempt_budget
        self.workspace_quota = workspace_quota
        self.circuit_breaker = circuit_breaker or ModelCircuitBreaker()

    async def _require_support_pilot_budget(self, context: WorkspaceExecutionContext) -> None:
        if not isinstance(self.repository, SqlAlchemyModelGatewayRepository):
            return
        pilot = await self.repository.session.get(SupportPilotBudget, UUID(context.workspace_id))
        if pilot is not None and (
            getattr(self.attempt_budget, "supports_pilot_budget", False) is not True
        ):
            raise ModelAttemptBudgetError(
                "SUPPORT_PILOT_BINDING_REQUIRED",
                "This pilot workspace requires a stage-bound model reservation.",
            )

    async def generate(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        request: ModelRequest,
    ) -> ModelResponse:
        await self._require_support_pilot_budget(context)
        chain = await self.resolver.resolve_chain(
            context,
            model_profile_id,
            required_capabilities=effective_capability_requirements(request, "generate"),
        )
        return await self._generate_chain(context, model_profile_id, chain, request)

    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> ModelResponse:
        """Execute the non-secret identities frozen in a published AgentVersion."""
        prepared = await self.prepare_resolved(context, plan, request, operation="generate")
        return await prepared.generate_resolved(context, plan, request)

    async def prepare_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        operation: Literal["generate", "stream"],
    ) -> _PreparedModelGateway:
        """Resolve frozen credentials while the repository session is still open."""

        started = time.perf_counter()
        await self._require_support_pilot_budget(context)
        chain, credentials = await self._prepare_frozen_execution(
            context, plan, request, operation=operation
        )
        result = _PreparedModelGateway(self, plan, chain, credentials)
        result.prepare_ms = (time.perf_counter() - started) * 1000
        return result

    async def _prepare_frozen_execution(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        operation: Literal["generate", "stream"],
    ) -> tuple[tuple[ResolvedModelProfile, ...], dict[UUID, ProviderCredential]]:
        required = effective_capability_requirements(request, operation)
        try:
            workspace_id = UUID(context.workspace_id)
        except (TypeError, ValueError):
            raise ModelGatewayError(
                ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID
            ) from None

        adapter_profiles: list[ResolvedModelProfile] = []
        credentials: dict[UUID, ProviderCredential] = {}
        for frozen in plan.chain:
            if frozen.workspace_id != workspace_id:
                raise ModelGatewayError(ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID)
            try:
                validate_capabilities(frozen.capabilities, required)
                credential = await self._enabled_frozen_credential(context, frozen)
            except ModelGatewayError as error:
                if error.code is ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH:
                    raise
                raise ModelGatewayError(
                    ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID
                ) from None
            adapter_profiles.append(
                ResolvedModelProfile(
                    id=frozen.id,
                    workspace_id=frozen.workspace_id,
                    provider_credential_id=frozen.provider_credential_id,
                    model=frozen.model,
                    temperature=frozen.temperature,
                    max_tokens=frozen.max_tokens,
                    timeout_seconds=frozen.timeout_seconds,
                    fallback_profile_id=None,
                    capabilities=frozen.capabilities,
                )
            )
            credentials[frozen.id] = credential
        return tuple(adapter_profiles), credentials

    async def _generate_chain(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        chain: tuple[ResolvedModelProfile, ...],
        request: ModelRequest,
        *,
        credentials: Mapping[UUID, ProviderCredential] | None = None,
        prepare_ms: float | None = None,
        context_ms: float | None = None,
        signature: str | None = None,
        before_provider_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> ModelResponse:
        started = time.perf_counter()
        span = await _start_trace_span(
            self.trace_sink,
            "model.generate",
            _initial_trace_attributes(context, model_profile_id),
        )
        span = GatewayTiming(
            span,
            started,
            prepare_ms,
            operation="generate",
            context_ms=context_ms,
            signature=signature,
        )
        attempt_count = 0
        fallback_used = False
        provider: str | None = None
        model: str | None = None
        pending_attempt: CircuitAttempt | None = None
        rejected_response: ModelResponse | None = None
        active_budget_reservation: ModelAttemptBudgetReservation | None = None
        transport_failure: TransportFailure | None = None
        try:
            last_error: ModelGatewayError | None = None
            for profile_index, profile in enumerate(chain):
                if rejected_response is not None:
                    await self._trace_empty_before_fallback(
                        context, chain[profile_index - 1].id, attempt_count, rejected_response
                    )
                    rejected_response = None
                fallback_used = profile_index > 0
                model = profile.model
                provider = None
                credential = (
                    credentials[profile.id]
                    if credentials is not None
                    else await self._enabled_credential(context, profile.provider_credential_id)
                )
                provider = credential.provider
                if self.workspace_quota is not None and (
                    credential.workspace_id != profile.workspace_id
                    or credential.id != profile.provider_credential_id
                ):
                    raise ModelAttemptBudgetError(
                        "WORKSPACE_SCOPE_INVALID", "Invalid credential scope."
                    )
                mode = None
                if isinstance(self.adapter, ProviderRegistry):
                    mode = self.adapter.preflight(
                        profile,
                        credential,
                        request,
                        workspace_id=context.workspace_id,
                        stream=False,
                    )
                for attempt in range(request.retry_policy.max_attempts):
                    pending_attempt = self.circuit_breaker.acquire_attempt(
                        credential.provider,
                        profile.model,
                        base_url=credential.base_url,
                        workspace_id=context.workspace_id,
                        credential_id=credential.id,
                    )
                    if pending_attempt is None:
                        last_error = ModelGatewayError(
                            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                            retryable=True,
                        )
                        break
                    attempt_kind = _attempt_kind(profile_index, attempt)
                    dispatch = DispatchState()
                    try:
                        async with (
                            self.workspace_quota.reserve(
                                context, profile, request, provider, "generate", dispatch=dispatch
                            )
                            if self.workspace_quota is not None
                            else nullcontext()
                        ) as slot:
                            await check_dispatch()
                            active_budget_reservation = await self._reserve_attempt(
                                context,
                                profile,
                                request,
                                provider=provider,
                                operation="generate",
                                profile_index=profile_index,
                                attempt_index=attempt,
                                attempt_kind=attempt_kind,
                            )
                            # A durable caller may fence each physical send, including
                            # a retry/fallback chosen by the gateway after a timeout.
                            # A refused fence must exit the chain without touching an adapter.
                            if before_provider_attempt is not None:
                                await before_provider_attempt()
                            await check_dispatch()
                            if slot is not None:
                                slot.check()
                            span.begin(
                                self.adapter.name_for(profile)
                                if isinstance(self.adapter, ProviderRegistry)
                                else None,
                                mode,
                            )
                            dispatch.started = True
                            attempt_count += 1
                            async with asyncio.timeout(float(profile.timeout_seconds)):
                                with span.bind():
                                    response = await self.adapter.complete(
                                        profile, credential, request
                                    )
                                    if slot is not None:
                                        slot.check()
                        try:
                            _validate_usable_response(response)
                        except EmptyModelResponseError:
                            # The provider completed this attempt. Keep its committed
                            # hold for reconciliation, just as for a usable response.
                            rejected_response = response
                            active_budget_reservation = None
                            raise
                        active_budget_reservation = None
                        pending_attempt.success()
                        pending_attempt = None
                        await _end_trace_span(
                            span,
                            attributes=_response_trace_attributes(
                                context,
                                model_profile_id,
                                started=started,
                                attempt_count=attempt_count,
                                fallback_used=fallback_used,
                                response=response,
                            ),
                        )
                        return response
                    except TimeoutError:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        pending_attempt.failure(ModelGatewayErrorCode.MODEL_TIMEOUT)
                        pending_attempt = None
                        if self.workspace_quota is not None or span.send_started:
                            transport_failure = "timeout"
                            raise _unknown_dispatch() from None
                        last_error = ModelGatewayError(
                            ModelGatewayErrorCode.MODEL_TIMEOUT, retryable=True
                        )
                        if attempt + 1 >= request.retry_policy.max_attempts:
                            break
                        await self._wait_for_retry(last_error)
                    except ModelGatewayError as error:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        if error.retryable:
                            pending_attempt.failure(error.code)
                        else:
                            pending_attempt.release()
                        pending_attempt = None
                        if self.workspace_quota is not None and _ambiguous(error):
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        if _lost_dispatch(span, error):
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        if (
                            error.code is ModelGatewayErrorCode.MODEL_TIMEOUT
                            and not error.retryable
                        ):
                            raise
                        # Only runtime can shrink the request before another send.
                        if error.code is ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED:
                            raise
                        last_error = error
                        if not error.retryable or attempt + 1 >= request.retry_policy.max_attempts:
                            break
                        await self._wait_for_retry(error)
                    except ModelAttemptBudgetError:
                        # An explicit dispatch decision is terminal, even without
                        # workspace quota. Never turn it into a fallback signal.
                        if dispatch.started:
                            await self._mark_unknown_outcome(active_budget_reservation)
                        raise
                    except Exception as error:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        pending_attempt.release()
                        pending_attempt = None
                        if self.workspace_quota is not None or span.send_started:
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        raise
            if last_error is not None:
                raise last_error
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)
        except (asyncio.CancelledError, GeneratorExit):
            await self._mark_cancelled_unknown_outcome(active_budget_reservation)
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="cancelled",
                failure_code="CANCELLED",
            )
            raise
        except ModelAttemptBudgetError as error:
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    transport_failure=transport_failure,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=error.code,
            )
            raise
        except ModelGatewayError as error:
            if active_budget_reservation is not None:
                await self._mark_unknown_outcome(active_budget_reservation)
            await _end_trace_span(
                span,
                attributes=_response_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    response=rejected_response,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=error.code.value,
            )
            raise
        except Exception:
            if active_budget_reservation is not None:
                await self._mark_unknown_outcome(active_budget_reservation)
            normalized = ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=normalized.code.value,
            )
            raise normalized from None
        finally:
            # Only an admitted, unsettled attempt can owe a probe release.
            if pending_attempt is not None:
                pending_attempt.release()

    def stream(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]:
        return self._stream(context, model_profile_id, request)

    def stream_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]:
        """Stream using the immutable model chain from a published version."""

        return self._stream(
            context,
            plan.primary.id,
            replace(request, retry_policy=plan.retry_policy),
            frozen_plan=plan,
        )

    async def _prepare_frozen_stream(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
    ) -> tuple[tuple[ResolvedModelProfile, ...], dict[UUID, ProviderCredential]]:
        return await self._prepare_frozen_execution(context, plan, request, operation="stream")

    async def _stream(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
        request: ModelRequest,
        *,
        frozen_plan: ResolvedModelExecutionPlan | None = None,
        prepare_ms: float | None = None,
        context_ms: float | None = None,
        signature: str | None = None,
        prepared: tuple[tuple[ResolvedModelProfile, ...], Mapping[UUID, ProviderCredential]]
        | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        started = time.perf_counter()
        span = await _start_trace_span(
            self.trace_sink,
            "model.generate",
            _initial_trace_attributes(context, model_profile_id),
        )
        span = GatewayTiming(
            span,
            started,
            prepare_ms,
            operation="stream",
            context_ms=context_ms,
            signature=signature,
        )
        receipt_recorded = False
        attempt_count = 0
        fallback_used = False
        provider: str | None = None
        model: str | None = None
        pending_attempt: CircuitAttempt | None = None
        rejected_response: ModelResponse | None = None
        active_budget_reservation: ModelAttemptBudgetReservation | None = None
        transport_failure: TransportFailure | None = None
        try:
            if prepared is None:
                await self._require_support_pilot_budget(context)
            if prepared is not None:
                chain, credentials = prepared
            elif frozen_plan is None:
                chain = await self.resolver.resolve_chain(
                    context,
                    model_profile_id,
                    required_capabilities=effective_capability_requirements(request, "stream"),
                )
                credentials: Mapping[UUID, ProviderCredential] | None = None
            else:
                prepare_start = time.perf_counter()
                chain, credentials = await self._prepare_frozen_stream(
                    context, frozen_plan, request
                )
                snapshot = gateway_snapshot(frozen_plan)
                span.signature = snapshot["signature"] if snapshot["comparable"] else None
                span.prepare_ms = (time.perf_counter() - prepare_start) * 1000
            last_error: ModelGatewayError | None = None
            for profile_index, profile in enumerate(chain):
                if rejected_response is not None:
                    await self._trace_empty_before_fallback(
                        context, chain[profile_index - 1].id, attempt_count, rejected_response
                    )
                    rejected_response = None
                fallback_used = profile_index > 0
                model = profile.model
                provider = None
                credential = (
                    credentials[profile.id]
                    if credentials is not None
                    else await self._enabled_credential(context, profile.provider_credential_id)
                )
                provider = credential.provider
                if self.workspace_quota is not None and (
                    credential.workspace_id != profile.workspace_id
                    or credential.id != profile.provider_credential_id
                ):
                    raise ModelAttemptBudgetError(
                        "WORKSPACE_SCOPE_INVALID", "Invalid credential scope."
                    )
                mode = None
                if isinstance(self.adapter, ProviderRegistry):
                    mode = self.adapter.preflight(
                        profile, credential, request, workspace_id=context.workspace_id, stream=True
                    )
                for attempt in range(request.retry_policy.max_attempts):
                    pending_attempt = self.circuit_breaker.acquire_attempt(
                        credential.provider,
                        profile.model,
                        base_url=credential.base_url,
                        workspace_id=context.workspace_id,
                        credential_id=credential.id,
                    )
                    if pending_attempt is None:
                        last_error = ModelGatewayError(
                            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                            retryable=True,
                        )
                        break
                    attempt_kind = _attempt_kind(profile_index, attempt)
                    dispatch = DispatchState()
                    try:
                        async with (
                            self.workspace_quota.reserve(
                                context, profile, request, provider, "stream", dispatch=dispatch
                            )
                            if self.workspace_quota is not None
                            else nullcontext()
                        ) as slot:
                            await check_dispatch()
                            active_budget_reservation = await self._reserve_attempt(
                                context,
                                profile,
                                request,
                                provider=provider,
                                operation="stream",
                                profile_index=profile_index,
                                attempt_index=attempt,
                                attempt_kind=attempt_kind,
                            )
                            buffered: list[ModelStreamEvent] = []
                            prefix_length = 0
                            visible = False
                            stream_usage = None
                            final_response: ModelResponse | None = None
                            await check_dispatch()
                            if slot is not None:
                                slot.check()
                            span.begin(
                                self.adapter.name_for(profile)
                                if isinstance(self.adapter, ProviderRegistry)
                                else None,
                                mode,
                            )
                            dispatch.started = True
                            attempt_count += 1
                            timeout = float(profile.timeout_seconds)
                            events = self.adapter.stream(profile, credential, request)
                            if slot is not None:
                                events = leased_events(events, slot, timeout)
                            async with aclosing(span.stream(events, timeout)) as events:
                                async for event in events:
                                    if event.usage is not None:
                                        stream_usage = event.usage
                                    if event.response is not None:
                                        active_budget_reservation = None
                                        final_response = event.response
                                        if (
                                            final_response.usage is None
                                            and stream_usage is not None
                                        ):
                                            final_response = replace(
                                                final_response, usage=stream_usage
                                            )
                                            event = replace(event, response=final_response)
                                        try:
                                            _validate_usable_response(final_response)
                                        except EmptyModelResponseError:
                                            rejected_response = final_response
                                            raise
                                        # COMPLETED is terminal. Release the provider and
                                        # settle the span before handing it to a consumer
                                        # that may close without asking for another event.
                                        completed = event
                                        break
                                    delta = event.message_delta
                                    if delta == "":
                                        continue
                                    if visible:
                                        yield event
                                        continue
                                    if delta is not None and not has_visible_content(delta):
                                        # Keep ordinary indentation, but never retain an
                                        # unlimited prefix or abandon a pending receipt.
                                        prefix_length += len(delta)
                                        if prefix_length <= _MAX_INVISIBLE_PREFIX:
                                            buffered.append(event)
                                        continue
                                    if event.event_type is ModelStreamEventType.USAGE:
                                        # Non-empty text fragments already count at least
                                        # one code point each. Allow room for the trailer.
                                        if len(buffered) >= _MAX_INVISIBLE_PREFIX + 2:
                                            raise ModelGatewayError(
                                                ModelGatewayErrorCode.MODEL_BAD_RESPONSE
                                            )
                                        buffered.append(event)
                                        continue
                                    visible = True
                                    for buffered_event in buffered:
                                        yield buffered_event
                                    buffered.clear()
                                    yield event
                                if final_response is None:
                                    raise ModelGatewayError(
                                        ModelGatewayErrorCode.MODEL_BAD_RESPONSE
                                    )
                    except TimeoutError:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        pending_attempt.failure(ModelGatewayErrorCode.MODEL_TIMEOUT)
                        pending_attempt = None
                        if self.workspace_quota is not None or span.send_started:
                            transport_failure = "timeout"
                            raise _unknown_dispatch() from None
                        if visible:
                            raise ModelGatewayError(
                                ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
                            ) from None
                        last_error = ModelGatewayError(
                            ModelGatewayErrorCode.MODEL_TIMEOUT,
                            retryable=True,
                        )
                        if attempt + 1 >= request.retry_policy.max_attempts:
                            break
                        await self._wait_for_retry(last_error)
                        continue
                    except ModelGatewayError as error:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        if error.retryable:
                            pending_attempt.failure(error.code)
                        else:
                            pending_attempt.release()
                        pending_attempt = None
                        if self.workspace_quota is not None and _ambiguous(error):
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        if visible:
                            raise ModelGatewayError(
                                ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
                            ) from None
                        if _lost_dispatch(span, error):
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        if (
                            error.code is ModelGatewayErrorCode.MODEL_TIMEOUT
                            and not error.retryable
                        ):
                            raise
                        # Only runtime can shrink the request before another send.
                        if error.code is ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED:
                            raise
                        last_error = error
                        if not error.retryable or attempt + 1 >= request.retry_policy.max_attempts:
                            break
                        await self._wait_for_retry(error)
                        continue
                    except ModelAttemptBudgetError:
                        # An explicit dispatch decision is terminal, even without
                        # workspace quota. Never turn it into a fallback signal.
                        if dispatch.started:
                            await self._mark_unknown_outcome(active_budget_reservation)
                        raise
                    except Exception as error:
                        if not dispatch.started:
                            raise
                        await self._mark_unknown_outcome(active_budget_reservation)
                        active_budget_reservation = None
                        pending_attempt.release()
                        pending_attempt = None
                        if self.workspace_quota is not None or span.send_started:
                            transport_failure = transport_failure_kind(error)
                            raise _unknown_dispatch() from None
                        if visible:
                            raise ModelGatewayError(
                                ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
                            ) from None
                        last_error = ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
                        break
                    pending_attempt.success()
                    pending_attempt = None
                    await _end_trace_span(
                        span,
                        attributes=_response_trace_attributes(
                            context,
                            model_profile_id,
                            started=started,
                            attempt_count=attempt_count,
                            fallback_used=fallback_used,
                            response=final_response,
                            provider=provider,
                            model=model,
                        ),
                    )
                    receipt_recorded = True
                    for buffered_event in buffered:
                        # A content-filter refusal can finish without visible text.
                        if buffered_event.message_delta is None:
                            yield buffered_event
                    yield completed
                    return
            if last_error is not None:
                raise last_error
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)
        except (asyncio.CancelledError, GeneratorExit):
            if receipt_recorded:
                raise
            await self._mark_cancelled_unknown_outcome(active_budget_reservation)
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="cancelled",
                failure_code="CANCELLED",
            )
            raise
        except ModelAttemptBudgetError as error:
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    transport_failure=transport_failure,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=error.code,
            )
            raise
        except ModelGatewayError as error:
            if active_budget_reservation is not None:
                await self._mark_unknown_outcome(active_budget_reservation)
            await _end_trace_span(
                span,
                attributes=_response_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    response=rejected_response,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=error.code.value,
            )
            raise
        except Exception:
            if active_budget_reservation is not None:
                await self._mark_unknown_outcome(active_budget_reservation)
            normalized = ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
            await _end_trace_span(
                span,
                attributes=_failure_trace_attributes(
                    context,
                    model_profile_id,
                    started=started,
                    attempt_count=attempt_count,
                    fallback_used=fallback_used,
                    provider=provider,
                    model=model,
                ),
                status="error",
                failure_code=normalized.code.value,
            )
            raise normalized from None
        finally:
            # Only an admitted, unsettled attempt can owe a probe release.
            if pending_attempt is not None:
                pending_attempt.release()

    async def _trace_empty_before_fallback(
        self,
        context: WorkspaceExecutionContext,
        profile_id: UUID,
        attempt: int,
        response: ModelResponse,
    ) -> None:
        # The logical span will describe the next profile. Preserve this physical
        # response's measured usage under the profile that actually incurred it.
        attrs = _initial_trace_attributes(context, profile_id)
        span = await _start_trace_span(self.trace_sink, "model.empty_response", attrs)
        await _end_trace_span(
            span,
            attributes={
                **attrs,
                **_receipt_trace_attributes(response),
                "attempt": attempt,
                "output_limit_reached": response.finish_reason == "length",
            },
            status="error",
            failure_code=ModelGatewayErrorCode.MODEL_BAD_RESPONSE.value,
        )

    async def _wait_for_retry(self, error: ModelGatewayError) -> None:
        retry_after = error.retry_after_seconds
        if retry_after is None:
            return
        jitter = random.uniform(0.0, min(0.25, retry_after * 0.1))
        await asyncio.sleep(min(MAX_RETRY_AFTER_SECONDS, retry_after + jitter))

    async def _reserve_attempt(
        self,
        context: WorkspaceExecutionContext,
        profile: ResolvedModelProfile,
        request: ModelRequest,
        *,
        provider: str,
        operation: Literal["generate", "stream"],
        profile_index: int,
        attempt_index: int,
        attempt_kind: ModelAttemptKind,
    ) -> ModelAttemptBudgetReservation | None:
        if self.attempt_budget is None:
            return None
        return await self.attempt_budget.reserve_attempt(
            context,
            profile,
            request,
            provider=provider,
            operation=operation,
            profile_index=profile_index,
            attempt_index=attempt_index,
            attempt_kind=attempt_kind,
        )

    async def _mark_unknown_outcome(
        self,
        reservation: ModelAttemptBudgetReservation | None,
    ) -> None:
        if reservation is None:
            return
        if self.attempt_budget is None:
            raise ModelAttemptBudgetError(
                "RUN_BUDGET_BINDING_UNAVAILABLE",
                "The Run budget adapter disappeared after reservation.",
            )
        await self.attempt_budget.mark_unknown_outcome(reservation)

    async def _mark_cancelled_unknown_outcome(
        self,
        reservation: ModelAttemptBudgetReservation | None,
    ) -> None:
        if reservation is None:
            return
        try:
            task = asyncio.create_task(self._mark_unknown_outcome(reservation))
            # The caller re-raises cancellation after this single settlement finishes.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
        except Exception as error:
            # The original reservation remains committed, but changing a
            # cancellation into a budget error would lose the caller's
            # cancellation semantics.  Keep the safe hold and report the
            # persistence failure without logging provider content.
            logger.warning(
                "model_budget_unknown_outcome_persistence_failed: %s",
                type(error).__name__,
            )

    async def health(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
    ) -> ModelHealthResult:
        try:
            await self._require_support_pilot_budget(context)
            chain = await self.resolver.resolve_chain(context, model_profile_id)
            profile = chain[0]
            if self.workspace_quota is not None or self.attempt_budget is not None:
                # Provider health is a billable completion. Test only this profile,
                # with the same one-attempt ping and all physical dispatch guards.
                ping = ModelRequest(messages=(ModelMessage(role="user", content="ping"),))
                await self._generate_chain(context, model_profile_id, (profile,), ping)
            else:
                credential = await self._enabled_credential(context, profile.provider_credential_id)
                if isinstance(self.adapter, ProviderRegistry):
                    self.adapter.preflight(
                        profile,
                        credential,
                        ModelRequest(messages=(ModelMessage(role="user", content="ping"),)),
                        workspace_id=context.workspace_id,
                        stream=False,
                    )
                ticket = self.circuit_breaker.acquire_attempt(
                    credential.provider,
                    profile.model,
                    base_url=credential.base_url,
                    workspace_id=context.workspace_id,
                    credential_id=credential.id,
                )
                if ticket is None:
                    raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)
                try:
                    await check_dispatch()
                    async with asyncio.timeout(float(profile.timeout_seconds)):
                        await self.adapter.health(profile, credential)
                except TimeoutError:
                    ticket.failure(ModelGatewayErrorCode.MODEL_TIMEOUT)
                    raise ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT) from None
                except ModelGatewayError as error:
                    if error.retryable:
                        ticket.failure(error.code)
                    raise
                else:
                    ticket.success()
                finally:
                    ticket.release()
        except ModelAttemptBudgetError as error:
            return ModelHealthResult(status=ModelHealthStatus.UNAVAILABLE, failure_code=error.code)
        except ModelGatewayError as error:
            status = (
                ModelHealthStatus.DEGRADED
                if error.code == ModelGatewayErrorCode.MODEL_RATE_LIMITED
                else ModelHealthStatus.UNAVAILABLE
            )
            return ModelHealthResult(status=status, failure_code=error.code.value)
        return ModelHealthResult(status=ModelHealthStatus.HEALTHY)

    async def capabilities(
        self,
        context: WorkspaceExecutionContext,
        model_profile_id: UUID,
    ) -> ModelCapabilities:
        chain = await self.resolver.resolve_chain(context, model_profile_id)
        return chain[0].capabilities

    async def prompt_cache_capabilities(
        self, context: WorkspaceExecutionContext, model_profile_id: UUID
    ) -> tuple[tuple[UUID, PromptCacheCapability], ...]:
        """Describe the currently configured routes without claiming cache hits.

        This is a read of the current profile chain, not a frozen Run decision;
        the provider adapter must explicitly recognize a route to report support.
        """
        chain = await self.resolver.resolve_chain(context, model_profile_id)
        inspect_cache = getattr(self.adapter, "prompt_cache_capability", None)
        results = []
        for profile in chain:
            credential = await self._enabled_credential(context, profile.provider_credential_id)
            try:
                capability = inspect_cache(profile, credential) if callable(inspect_cache) else None
            except Exception:
                capability = None
            if not isinstance(capability, PromptCacheCapability):
                capability = PromptCacheCapability(CacheSupport.UNKNOWN, CacheSupport.UNKNOWN)
            results.append((profile.id, capability))
        return tuple(results)

    async def _enabled_credential(
        self,
        context: WorkspaceExecutionContext,
        credential_id: UUID,
    ) -> ProviderCredential:
        credential = await self.repository.get_provider_credential(context, credential_id)
        if credential is None or credential.enabled is False:
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROFILE_DISABLED)
        return credential

    async def _enabled_frozen_credential(
        self,
        context: WorkspaceExecutionContext,
        profile: ResolvedModelExecutionProfile,
    ) -> ProviderCredential:
        credential = await self.repository.get_provider_credential(
            context, profile.provider_credential_id
        )
        if (
            credential is None
            or credential.enabled is False
            or credential.id != profile.provider_credential_id
            or credential.workspace_id != profile.workspace_id
            or credential.provider != profile.provider
        ):
            raise ModelGatewayError(ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID)
        if profile.provider_egress is not None:
            try:
                current_base_url = normalize_provider_base_url(credential.base_url)
            except ProviderEgressError:
                raise ModelGatewayError(
                    ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID
                ) from None
            # For policy v1, two null values bind to the fixed builtin endpoint
            # selected later by provider. They never authorize SDK or
            # environment-driven routing.
            if current_base_url != profile.provider_egress.base_url:
                raise ModelGatewayError(ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID)
        return credential


@dataclass(frozen=True)
class QuotaGatewayFactory:
    """Wrap a production factory without mutating a possibly shared gateway."""

    factory: Callable[[AsyncSession], ModelGateway]
    quota: WorkspaceModelQuota | WorkspaceQuotas

    def __call__(self, session: AsyncSession) -> ModelGatewayService:
        gateway = self.factory(session)
        if not isinstance(gateway, ModelGatewayService) or (
            gateway.workspace_quota is not None and gateway.workspace_quota is not self.quota
        ):
            raise ModelAttemptBudgetError(
                "WORKSPACE_QUOTA_UNAVAILABLE", "Gateway cannot enforce workspace quotas."
            )
        guarded = copy.copy(gateway)
        guarded.workspace_quota = self.quota
        return guarded


class SessionScopedModelGenerator:
    """Resolve a frozen request in PostgreSQL and release the connection before generation."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gateway_factory: Callable[[AsyncSession], ModelGatewayService],
    ) -> None:
        self.session_factory = session_factory
        self.gateway_factory = gateway_factory

    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        before_provider_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> ModelResponse:
        async with self.session_factory() as session:
            gateway = self.gateway_factory(session)
            prepared = await gateway.prepare_resolved(context, plan, request, operation="generate")
        if before_provider_attempt is not None:
            parameters = inspect.signature(prepared.generate_resolved).parameters
            if "before_provider_attempt" in parameters:
                return await prepared.generate_resolved(
                    context, plan, request, before_provider_attempt=before_provider_attempt
                )
            # A custom prepared generator may expose only a single dispatch.
            await before_provider_attempt()
        return await prepared.generate_resolved(context, plan, request)


class SqlAlchemyModelGateway(ModelGatewayService):
    _shared_circuit_breaker = ModelCircuitBreaker()

    def __init__(
        self,
        session: AsyncSession,
        adapter: ModelProviderAdapter | None = None,
        trace_sink: TraceSink | None = None,
        credential_cipher: ProviderCredentialCipher | None = None,
        attempt_budget: ModelAttemptBudget | None = None,
        circuit_breaker: ModelCircuitBreaker | None = None,
        workspace_quota: WorkspaceModelQuota | WorkspaceQuotas | None = None,
    ) -> None:
        super().__init__(
            SqlAlchemyModelGatewayRepository(session, credential_cipher=credential_cipher),
            adapter or ProviderRegistry(),
            trace_sink=trace_sink,
            attempt_budget=attempt_budget,
            workspace_quota=workspace_quota,
            circuit_breaker=circuit_breaker or self._shared_circuit_breaker,
        )


def _lost_dispatch(span: GatewayTiming, error: ModelGatewayError) -> bool:
    """No transparent retry after an unacknowledged provider send."""
    if isinstance(error, (EmptyModelResponseError, ProviderRejection)):
        return False  # An actual terminal response, not a lost reply.
    return span.send_started and error.code in (
        ModelGatewayErrorCode.MODEL_TIMEOUT,
        ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
        ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
        ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED,
    )


def _ambiguous(error: ModelGatewayError) -> bool:
    # Only an explicit refusal or a completed receipt rules out a lost reply.
    if isinstance(error, (EmptyModelResponseError, ProviderRejection)):
        return False
    return error.code not in {
        ModelGatewayErrorCode.MODEL_RATE_LIMITED,
        ModelGatewayErrorCode.MODEL_AUTH_FAILED,
        ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED,
    }


def _unknown_dispatch() -> ModelAttemptBudgetError:
    return ModelAttemptBudgetError("UNKNOWN_OUTCOME", "Provider dispatch could not be confirmed.")


def _attempt_kind(profile_index: int, attempt_index: int) -> ModelAttemptKind:
    if profile_index > 0:
        return ModelAttemptKind.FALLBACK
    if attempt_index > 0:
        return ModelAttemptKind.RETRY
    return ModelAttemptKind.MAIN_MODEL


def _validate_usable_response(response: ModelResponse) -> None:
    if not response.tool_calls and not has_visible_content(response.content):
        # A provider refusal is a semantic outcome, never a reason to route
        # around the provider's safety decision.
        if response.finish_reason in {"content_filter", "refusal"}:
            return
        receipt = replace(response, content="")
        rejected_responses = _rejected_model_responses.get()
        if rejected_responses is not None:
            rejected_responses.append(receipt)
        raise EmptyModelResponseError(
            output_limit_reached=response.finish_reason == "length", response=receipt
        )


def _initial_trace_attributes(
    context: WorkspaceExecutionContext,
    model_profile_id: UUID,
) -> dict[str, Any]:
    return {
        "request_id": context.request_id,
        "trace_id": context.organization.principal.trace_id,
        "workspace_id": context.workspace_id,
        "profile_id": str(model_profile_id),
    }


def _response_trace_attributes(
    context: WorkspaceExecutionContext,
    model_profile_id: UUID,
    *,
    started: float,
    attempt_count: int,
    fallback_used: bool,
    response: ModelResponse | None,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    attributes = _initial_trace_attributes(context, model_profile_id)
    attributes.update(
        {
            "provider": provider,
            "model": model,
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "attempt_count": attempt_count,
            "fallback_used": fallback_used,
        }
    )
    if response is not None:
        attributes.update(_receipt_trace_attributes(response))
    return attributes


def _receipt_trace_attributes(response: ModelResponse) -> dict[str, Any]:
    attributes: dict[str, Any] = {"provider": response.provider, "model": response.model}
    if response.finish_reason in ("length", "stop", "tool_calls", "function_call"):
        attributes["output_limit_reached"] = response.finish_reason == "length"
    if response.usage is not None:
        attributes.update(
            {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.total_tokens,
                "cached_tokens": response.usage.cached_tokens,
            }
        )
        if response.usage.reasoning_tokens is not None:
            attributes["reasoning_tokens"] = response.usage.reasoning_tokens
    if response.cost_estimate is not None:
        attributes.update(
            {
                "estimated_cost": response.cost_estimate.amount,
                "currency": response.cost_estimate.currency,
            }
        )
    return attributes


def _failure_trace_attributes(
    context: WorkspaceExecutionContext,
    model_profile_id: UUID,
    *,
    started: float,
    attempt_count: int,
    fallback_used: bool,
    provider: str | None,
    model: str | None,
    transport_failure: TransportFailure | None = None,
) -> dict[str, Any]:
    attributes = _response_trace_attributes(
        context,
        model_profile_id,
        started=started,
        attempt_count=attempt_count,
        fallback_used=fallback_used,
        response=None,
        provider=provider,
        model=model,
    )
    if transport_failure is not None:
        attributes["transport_failure"] = transport_failure
    return attributes


async def _start_trace_span(
    trace_sink: TraceSink,
    name: str,
    attributes: Mapping[str, Any],
) -> TraceSpan:
    try:
        return timed_span(await trace_sink.start_span(name, attributes=attributes), name)
    except Exception as error:
        logger.warning("trace start failed: %s", type(error).__name__)
        return NoopTraceSpan()


async def _end_trace_span(
    span: TraceSpan,
    *,
    attributes: Mapping[str, Any],
    status: str = "ok",
    failure_code: str | None = None,
) -> None:
    try:
        await span.end(attributes=attributes, status=status, failure_code=failure_code)
    except Exception as error:
        logger.warning("trace end failed: %s", type(error).__name__)


__all__ = [
    "ModelGatewayService",
    "ModelProviderAdapter",
    "QuotaGatewayFactory",
    "SessionScopedModelGenerator",
    "SqlAlchemyModelGateway",
]
