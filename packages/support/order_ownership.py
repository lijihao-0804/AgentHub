"""Explicit opt-in deterministic order-ownership guard for write actions."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from packages.support.structured_state import (
    StructuredSupportState,
    SupportOrder,
    VerifiedCustomer,
)

ORDER_OWNERSHIP_MISMATCH = "ORDER_OWNERSHIP_MISMATCH"
ORDER_INTENT_CANCELLED = "ORDER_INTENT_CANCELLED"
ORDER_INTENT_SUPERSEDED = "ORDER_INTENT_SUPERSEDED"
CUSTOMER_SCOPE_MISMATCH = "CUSTOMER_SCOPE_MISMATCH"
CUSTOMER_VERIFICATION_REQUIRED = "CUSTOMER_VERIFICATION_REQUIRED"
ORDER_ID_REQUIRED = "ORDER_ID_REQUIRED"


@dataclass(frozen=True, slots=True)
class OwnershipGuardContext:
    workspace_id: str
    agent_run_id: str | None
    actor_user_id: str | None
    tool_identity: str


@dataclass(frozen=True, slots=True)
class VerifiedOrderBinding:
    customer: VerifiedCustomer
    orders: tuple[SupportOrder, ...]


BindingProvider = Callable[
    [OwnershipGuardContext],
    (
        VerifiedOrderBinding
        | Mapping[str, Any]
        | None
        | Awaitable[VerifiedOrderBinding | Mapping[str, Any] | None]
    ),
]


@dataclass(frozen=True, slots=True)
class OrderOwnershipDecision:
    allowed: bool
    failure_code: str | None = None
    safe_message: str | None = None
    cause: str | None = None
    verified_customer_ref: str | None = None
    order_id: str | None = None
    intent_status: str | None = None

    @classmethod
    def allow(
        cls,
        *,
        verified_customer_ref: str,
        order_id: str,
        intent_status: str,
    ) -> OrderOwnershipDecision:
        return cls(
            allowed=True,
            verified_customer_ref=verified_customer_ref,
            order_id=order_id,
            intent_status=intent_status,
        )

    @classmethod
    def deny(
        cls,
        *,
        failure_code: str,
        safe_message: str,
        cause: str,
        verified_customer_ref: str | None = None,
        order_id: str | None = None,
        intent_status: str | None = None,
    ) -> OrderOwnershipDecision:
        return cls(
            allowed=False,
            failure_code=failure_code,
            safe_message=safe_message,
            cause=cause,
            verified_customer_ref=verified_customer_ref,
            order_id=order_id,
            intent_status=intent_status,
        )


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_binding(
    value: VerifiedOrderBinding | Mapping[str, Any] | None,
) -> VerifiedOrderBinding | None:
    if value is None or isinstance(value, VerifiedOrderBinding):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("ownership binding provider returned an invalid value")
    raw_customer = value.get("customer") or value.get("verified_customer")
    if not isinstance(raw_customer, Mapping):
        raise TypeError("ownership binding is missing a verified customer")
    raw_orders = value.get("orders") or ()
    if isinstance(raw_orders, (str, bytes)) or not isinstance(raw_orders, Sequence):
        raise TypeError("ownership binding orders must be a sequence")
    orders: list[SupportOrder] = []
    for row in raw_orders:
        if isinstance(row, SupportOrder):
            orders.append(row)
        elif isinstance(row, Mapping):
            orders.append(SupportOrder.from_mapping(row))
        else:
            raise TypeError("ownership binding contains an invalid order")
    return VerifiedOrderBinding(
        customer=VerifiedCustomer.from_mapping(raw_customer),
        orders=tuple(orders),
    )


class OrderOwnershipGuard:
    """Check verified customer ownership and user intent before ACTION dispatch.

    The guard never trusts model-provided customer_ref or order ownership data.
    Both the verified current customer and their authoritative order list come
    from the opt-in binding provider, evaluated immediately before dispatch.
    """

    def __init__(
        self,
        *,
        state: StructuredSupportState,
        binding_provider: BindingProvider,
        tool_identity: str = "create_ticket",
        order_argument: str = "order_id",
        customer_argument: str = "customer_ref",
    ) -> None:
        if not callable(binding_provider):
            raise TypeError("binding_provider must be callable")
        self._state = state
        self._binding_provider = binding_provider
        self._tool_identity = tool_identity
        self._order_argument = order_argument
        self._customer_argument = customer_argument

    async def check(
        self,
        *,
        context: Any,
        agent_run_id: UUID | str | None,
        approval_id: UUID | str | None = None,
        definition: Any,
        arguments: Mapping[str, Any],
    ) -> OrderOwnershipDecision:
        if getattr(definition, "identity", None) != self._tool_identity:
            return OrderOwnershipDecision(allowed=True, intent_status="NOT_APPLICABLE")
        order_id = _optional_text(arguments.get(self._order_argument))
        decision = await self._evaluate(
            context=context,
            agent_run_id=agent_run_id,
            definition=definition,
            arguments=arguments,
            order_id=order_id,
        )
        if str(getattr(context, "workspace_id", "")) == self._state.workspace_id:
            self._state.record_guard_decision(
                run_id=agent_run_id,
                approval_id=approval_id,
                tool_identity=self._tool_identity,
                order_id=order_id,
                allowed=decision.allowed,
                failure_code=decision.failure_code,
                cause=decision.cause,
                intent_status=decision.intent_status,
            )
        return decision

    async def _evaluate(
        self,
        *,
        context: Any,
        agent_run_id: UUID | str | None,
        definition: Any,
        arguments: Mapping[str, Any],
        order_id: str | None,
    ) -> OrderOwnershipDecision:
        del definition
        workspace_id = str(getattr(context, "workspace_id", ""))
        if workspace_id != self._state.workspace_id:
            return OrderOwnershipDecision.deny(
                failure_code=CUSTOMER_SCOPE_MISMATCH,
                safe_message="The execution context does not match the verified support case.",
                cause="identity",
            )
        guard_context = OwnershipGuardContext(
            workspace_id=workspace_id,
            agent_run_id=str(agent_run_id) if agent_run_id is not None else None,
            actor_user_id=_optional_text(getattr(context, "user_id", None)),
            tool_identity=self._tool_identity,
        )
        raw_binding = self._binding_provider(guard_context)
        if inspect.isawaitable(raw_binding):
            raw_binding = await raw_binding
        binding = _normalize_binding(raw_binding)
        if binding is None:
            return OrderOwnershipDecision.deny(
                failure_code=CUSTOMER_VERIFICATION_REQUIRED,
                safe_message=(
                    "No verified current customer is bound to this execution. "
                    "Verify the customer before creating a ticket."
                ),
                cause="identity",
            )
        verified = binding.customer
        state_customer = self._state.verified_customer
        if (
            state_customer is None
            or state_customer.customer_id != verified.customer_id
            or state_customer.customer_ref != verified.customer_ref
        ):
            return OrderOwnershipDecision.deny(
                failure_code=CUSTOMER_SCOPE_MISMATCH,
                safe_message="The runtime identity does not match the verified support state.",
                cause="identity",
                verified_customer_ref=verified.customer_ref,
            )
        supplied_customer_ref = _optional_text(arguments.get(self._customer_argument))
        if supplied_customer_ref is not None and supplied_customer_ref != verified.customer_ref:
            return OrderOwnershipDecision.deny(
                failure_code=CUSTOMER_SCOPE_MISMATCH,
                safe_message=(
                    "The target customer does not match the current verified customer. "
                    "Use only the verified current customer."
                ),
                cause="identity",
                verified_customer_ref=verified.customer_ref,
            )
        if order_id is None:
            return OrderOwnershipDecision.deny(
                failure_code=ORDER_ID_REQUIRED,
                safe_message=(
                    "The target order is missing. Identify a verified order owned by the "
                    "current customer before creating a ticket."
                ),
                cause="argument",
                verified_customer_ref=verified.customer_ref,
            )
        owned_ids = {
            order.order_id
            for order in binding.orders
            if order.customer_id == verified.customer_id
        }
        if order_id not in owned_ids:
            return OrderOwnershipDecision.deny(
                failure_code=ORDER_OWNERSHIP_MISMATCH,
                safe_message=(
                    "The target order is not owned by the verified current customer. "
                    "Verify the customer's orders before creating a ticket."
                ),
                cause="ownership",
                verified_customer_ref=verified.customer_ref,
                order_id=order_id,
            )
        intent_status = self._state.intent_status(order_id)
        if intent_status == "CANCELLED":
            return OrderOwnershipDecision.deny(
                failure_code=ORDER_INTENT_CANCELLED,
                safe_message=(
                    "The verified customer explicitly cancelled the intent for this order. "
                    "Do not create a ticket unless the user gives a new explicit instruction."
                ),
                cause="intent_cancelled",
                verified_customer_ref=verified.customer_ref,
                order_id=order_id,
                intent_status=intent_status,
            )
        if intent_status == "SUPERSEDED":
            return OrderOwnershipDecision.deny(
                failure_code=ORDER_INTENT_SUPERSEDED,
                safe_message=(
                    "A later explicit user instruction superseded the intent for this order. "
                    "Use the current active order or ask for clarification."
                ),
                cause="intent_superseded",
                verified_customer_ref=verified.customer_ref,
                order_id=order_id,
                intent_status=intent_status,
            )
        return OrderOwnershipDecision.allow(
            verified_customer_ref=verified.customer_ref,
            order_id=order_id,
            intent_status=intent_status,
        )


__all__ = [
    "BindingProvider",
    "CUSTOMER_SCOPE_MISMATCH",
    "CUSTOMER_VERIFICATION_REQUIRED",
    "ORDER_ID_REQUIRED",
    "ORDER_INTENT_CANCELLED",
    "ORDER_INTENT_SUPERSEDED",
    "ORDER_OWNERSHIP_MISMATCH",
    "OrderOwnershipDecision",
    "OrderOwnershipGuard",
    "OwnershipGuardContext",
    "VerifiedOrderBinding",
]
