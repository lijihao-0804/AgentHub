"""Offline-only M4 attempt accounting. Never loaded during runtime composition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from packages.agent_runtime.frozen import (
    SUMMARY_NON_THINKING_COUNTER_ID,
    SUMMARY_NON_THINKING_COUNTER_REVISION,
    SUMMARY_NON_THINKING_MODEL,
    SUMMARY_NON_THINKING_PROVIDER,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelRequest,
    ModelResponse,
)
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

if TYPE_CHECKING:
    from packages.agent_runtime.summary.experiment_permit import LocalSummaryExperimentPermit

__all__ = ["LocalExperimentModelAttemptBudget"]


@dataclass(slots=True)
class _LocalAttemptRecord:
    run_reservation: Any
    experiment_reservation: Any
    provider: str
    model: str


class LocalExperimentModelAttemptBudget:
    """Compose each normal gateway attempt with the shared experiment ledger."""

    def __init__(self, permit: LocalSummaryExperimentPermit, delegate: Any, *, run_id: UUID):
        self._permit = permit
        self._delegate = delegate
        self._run_id = run_id
        self._records: dict[str, _LocalAttemptRecord] = {}

    def is_bound_to_run(self, workspace_id: UUID, run_id: UUID, call_identity: str) -> bool:
        return (
            run_id == self._run_id
            and workspace_id == self._permit.workspace_id
            and bool(call_identity)
            and self._delegate.is_bound_to_run(workspace_id, run_id, call_identity)
        )

    async def reserve_attempt(self, context, profile, request, **kwargs):
        reservation = await self._delegate.reserve_attempt(context, profile, request, **kwargs)
        if not isinstance(request, ModelRequest):
            await self._mark_run_budget_unknown(reservation)
            raise ModelAttemptBudgetError(
                "LOCAL_EXPERIMENT_REQUEST_INVALID", "A model request is required for accounting."
            )
        provider = str(kwargs.get("provider", ""))
        model = str(getattr(profile, "model", ""))
        attempt_kind = str(getattr(kwargs.get("attempt_kind"), "value", kwargs.get("attempt_kind")))
        attempt_id = (
            "m4-"
            + canonical_json_hash(
                {
                    "run": str(self._run_id),
                    "identity": reservation.attempt_identity,
                }
            )[:60]
        )
        try:
            request_identity = self._permit.request_hash(
                run_id=self._run_id,
                attempt_kind=attempt_kind,
                provider=provider,
                model=model,
                request=request,
                output_tokens=int(getattr(profile, "max_tokens", 0)),
                temperature=getattr(profile, "temperature", None),
            )
            input_counter = self._input_counter(request, request_identity)
            outer = self._permit.reserve_dispatch(
                attempt_id=attempt_id,
                run_id=self._run_id,
                attempt_kind=attempt_kind,
                provider=provider,
                model=model,
                request_identity=request_identity,
                estimated_input_tokens=32768,
                requested_output_tokens=int(getattr(profile, "max_tokens", 0)),
                maximum_cost_cny=reservation.cost_upper_bound.amount,
                currency=reservation.cost_upper_bound.currency,
                input_counter=input_counter,
            )
        except Exception as error:
            await self._mark_run_budget_unknown(reservation)
            raise ModelAttemptBudgetError(
                "LOCAL_EXPERIMENT_LEDGER_RESERVATION_FAILED",
                "The local experiment ledger rejected the model attempt.",
            ) from error
        self._records[reservation.attempt_identity] = _LocalAttemptRecord(
            reservation, outer, provider, model
        )
        return reservation

    async def mark_unknown_outcome(self, reservation: Any) -> None:
        record = self._records.pop(reservation.attempt_identity, None)
        await self._delegate.mark_unknown_outcome(reservation)
        if record is not None:
            self._permit.mark_unknown(
                record.experiment_reservation,
                reason="provider outcome could not be confirmed",
            )

    async def record_response(self, response: ModelResponse) -> None:
        if not isinstance(response, ModelResponse) or not self._records:
            return
        identity = next(reversed(self._records))
        record = self._records.pop(identity)
        if response.provider != record.provider or response.model != record.model:
            self._permit.mark_unknown(
                record.experiment_reservation,
                reason="provider response identity did not match the reserved attempt",
            )
            return
        usage = response.usage
        if usage is None:
            self._permit.mark_unknown(
                record.experiment_reservation,
                reason="provider response did not include token usage",
            )
            return
        self._permit.settle_response(
            record.experiment_reservation,
            usage=usage,
            provider=record.provider,
            model=record.model,
        )

    async def _mark_run_budget_unknown(self, reservation: Any) -> None:
        await self._delegate.mark_unknown_outcome(reservation)

    def _input_counter(self, request: ModelRequest, identity: str) -> dict[str, Any] | None:
        if request.request_mode is not AliyunDeepSeekRequestMode.NON_THINKING:
            return None
        try:
            tokens = self._permit.counter.count_frozen_summary_request(
                request,
                request_identity=self._permit.request_identity,
                provider=SUMMARY_NON_THINKING_PROVIDER,
                model=SUMMARY_NON_THINKING_MODEL,
            )
        except Exception as error:
            raise ModelAttemptBudgetError(
                "LOCAL_EXPERIMENT_COUNTER_REJECTED",
                "The request is outside the verified NON_THINKING counter shape.",
            ) from error
        if not 0 < tokens <= 32768:
            raise ModelAttemptBudgetError(
                "LOCAL_EXPERIMENT_COUNTER_INVALID", "The measured input is outside its limit."
            )
        return {
            "counter_id": SUMMARY_NON_THINKING_COUNTER_ID,
            "tokenizer_revision": SUMMARY_NON_THINKING_COUNTER_REVISION,
            "thinking_mode": "NON_THINKING",
            "tokens": tokens,
            "input_limit": 32768,
            "request_identity": identity,
        }
