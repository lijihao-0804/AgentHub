"""Opt-in bounded retries for overnight E3.5 Bailian runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from enum import StrEnum
from typing import Any

from benchmarks.experiments.e3_support_optimization.bailian_budget import (
    BudgetedE3BailianAdapter,
    E3ModelBudget,
)
from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, CostEstimate
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import (
    ModelAttemptBudgetError,
    ModelAttemptBudgetReservation,
    ModelAttemptKind,
)

OVERNIGHT_RETRY_DELAYS = (2.0, 6.0, 15.0)
_MICRO = 1_000_000
_RETRYABLE_CODES = frozenset({
    ModelGatewayErrorCode.MODEL_TIMEOUT,
    ModelGatewayErrorCode.MODEL_RATE_LIMITED,
    ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
})


class AttemptClassification(StrEnum):
    SETTLED = "SETTLED"
    RETRY = "RETRY"
    EXHAUSTED = "EXHAUSTED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class ProviderRequestSkipped(ModelGatewayError):
    """A provider HTTP 400; the physical attempt is held and never retried."""

    classification = AttemptClassification.SKIPPED
    status_code = 400

    def __init__(
        self,
        code: ModelGatewayErrorCode = ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
        message: str | None = None,
    ) -> None:
        if message is None and code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE:
            message = "The model provider rejected the request."
        super().__init__(code, retryable=False, message=message)


def _provider_status_code(error: BaseException) -> int | None:
    value = getattr(error, "status_code", None)
    if value is None:
        response = getattr(error, "response", None)
        value = getattr(response, "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_retryable(error: ModelGatewayError) -> bool:
    return error.retryable and error.code in _RETRYABLE_CODES


class OvernightE3BailianAdapter(BudgetedE3BailianAdapter):
    """Retry before dispatch succeeds, reserving each physical attempt in E3's ledger."""

    def __init__(
        self,
        budget: E3ModelBudget,
        client=None,
        *,
        reply_guard=None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        on_attempt: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(budget, client, reply_guard=reply_guard)
        self.sleep = sleep
        self.on_attempt = on_attempt

    @staticmethod
    def _raise_provider_error(error: BaseException, bound) -> None:
        try:
            LiteLLMProviderAdapter._raise_provider_error(error, bound)
        except ModelGatewayError as normalized:
            if (
                _provider_status_code(error) == 400
                and normalized.code in {
                    ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
                    ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH,
                }
            ):
                raise ProviderRequestSkipped(normalized.code, normalized.message) from None
            raise

    async def complete(self, profile, credential, request):
        initial = self.budget.active.get()
        if initial is None:
            raise ModelAttemptBudgetError(
                "E3_EXPERIMENT_BUDGET",
                "E3 model dispatch lacks a Run-bound reservation.",
            )
        self.budget.active.set(None)

        for attempt in range(1 + len(OVERNIGHT_RETRY_DELAYS)):
            reservation = (
                initial if attempt == 0 else self._reserve_retry_attempt(initial, attempt)
            )
            try:
                response = await self._dispatch_once(profile, credential, request, reservation)
            except ProviderRequestSkipped as error:
                self._set_status(reservation, "SKIPPED")
                self._notify(
                    reservation,
                    attempt,
                    AttemptClassification.SKIPPED,
                    retryable=False,
                    error_code=error.code,
                    http_status=400,
                )
                raise
            except ModelGatewayError as error:
                self._set_status(reservation, "UNKNOWN")
                if not _is_retryable(error):
                    self._notify(
                        reservation,
                        attempt,
                        AttemptClassification.FAILED,
                        retryable=False,
                        error_code=error.code,
                    )
                    raise
                if attempt == len(OVERNIGHT_RETRY_DELAYS):
                    self._notify(
                        reservation,
                        attempt,
                        AttemptClassification.EXHAUSTED,
                        retryable=True,
                        error_code=error.code,
                    )
                    raise
                delay = OVERNIGHT_RETRY_DELAYS[attempt]
                self._notify(
                    reservation,
                    attempt,
                    AttemptClassification.RETRY,
                    retryable=True,
                    error_code=error.code,
                    will_retry=True,
                    retry_delay_seconds=delay,
                )
                await self.sleep(delay)
                continue
            except BaseException:
                self._set_status(reservation, "UNKNOWN")
                raise

            self._notify(reservation, attempt, AttemptClassification.SETTLED, retryable=False)
            if self.reply_guard is not None:
                return self.reply_guard(response)
            return response

        raise AssertionError("Overnight E3 retry loop ended without an outcome.")

    async def _dispatch_once(self, profile, credential, request, reservation):
        response = await LiteLLMProviderAdapter.complete(
            self,
            profile,
            credential,
            replace(request, request_mode=AliyunDeepSeekRequestMode.NON_THINKING),
        )
        if response.usage is None:
            raise ModelAttemptBudgetError(
                "E3_EXPERIMENT_BUDGET",
                "Bailian did not return usage for an E3 request.",
            )
        estimate = self.budget._settle(
            reservation.attempt_identity,
            response.usage.input_tokens,
            response.usage.output_tokens,
            response.provider_response_id,
        )
        return replace(response, cost_estimate=CostEstimate(estimate, "CNY"))

    def _reserve_retry_attempt(
        self,
        initial: ModelAttemptBudgetReservation,
        attempt: int,
    ) -> ModelAttemptBudgetReservation:
        micros = initial.cost_upper_bound.amount * _MICRO
        upper = int(micros)
        if upper <= 0 or micros != upper:
            raise ModelAttemptBudgetError(
                "E3_EXPERIMENT_BUDGET",
                "E3 retry cost bound is not an exact positive micro-CNY amount.",
            )
        key = f"{initial.attempt_identity}#attempt={attempt}"
        self.budget._hold(key, upper)
        return ModelAttemptBudgetReservation(
            initial.workspace_id,
            initial.run_id,
            key,
            ModelAttemptKind.RETRY,
            initial.cost_upper_bound,
        )

    def _set_status(
        self,
        reservation: ModelAttemptBudgetReservation,
        status: str,
    ) -> None:
        with self.budget._transaction() as conn:
            conn.execute(
                "UPDATE attempt SET status=? WHERE id=? AND status='RESERVED'",
                (status, reservation.attempt_identity),
            )

    def _notify(
        self,
        reservation: ModelAttemptBudgetReservation,
        attempt: int,
        classification: AttemptClassification,
        *,
        retryable: bool,
        error_code: ModelGatewayErrorCode | None = None,
        http_status: int | None = None,
        will_retry: bool = False,
        retry_delay_seconds: float | None = None,
    ) -> None:
        if self.on_attempt is None:
            return
        self.on_attempt({
            "run_id": str(reservation.run_id),
            "attempt_identity": reservation.attempt_identity,
            "attempt": attempt,
            "classification": classification.value,
            "retryable": retryable,
            "error_code": error_code.value if error_code is not None else None,
            "http_status": http_status,
            "will_retry": will_retry,
            "retry_delay_seconds": retry_delay_seconds,
        })


__all__ = [
    "AttemptClassification",
    "OVERNIGHT_RETRY_DELAYS",
    "OvernightE3BailianAdapter",
    "ProviderRequestSkipped",
]
