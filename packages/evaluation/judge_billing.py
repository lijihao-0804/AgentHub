"""Price Judge calls separately from the evaluated AgentVersion's model chain."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import PricingSnapshot
from packages.evaluation.pricing import price_aggregate_usage
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.model_gateway.contracts import ModelUsage

KEY = "judge_attempts"
_attempts: ContextVar[list[dict] | None] = ContextVar("case_judge_attempts", default=None)


def _invalid():
    return AgentHubError(
        "EVALUATION_JUDGE_PRICING_INVALID",
        "Provide one valid workspace pricing snapshot per frozen judge, in member order.",
        422,
    )


async def judge_prices(session, workspace, profiles, *, ids=None, frozen=None):
    """Resolve create-time IDs or revalidate the exact frozen identities in the worker."""
    if frozen is not None:
        try:
            ids = [UUID(entry["pricing_id"]) for entry in frozen]
        except (ValueError, AttributeError, TypeError, KeyError):
            raise _invalid() from None
    if ids is None:
        return [None] * len(profiles), None
    if not ids or len(ids) != len(profiles):
        raise _invalid()
    refs = []
    prices = []
    for profile, identity in zip(profiles, ids, strict=True):
        price = await session.scalar(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == workspace, PricingSnapshot.id == identity
            )
        )
        if (
            price is None
            or price.workspace_id != workspace
            or price.id != identity
            or (price.provider, price.model) != (profile.provider, profile.model)
            or pricing_snapshot_content_hash(price) != price.content_hash
        ):
            raise _invalid()
        refs.append(
            {
                "judge_identity_hash": profile.identity_hash,
                "pricing_id": str(identity),
                "pricing_hash": price.content_hash,
            }
        )
        prices.append(price)
    if frozen is not None and refs != frozen:
        raise _invalid()
    return prices, refs


@contextmanager
def collect_judge_attempts():
    """Child tasks in one ensemble share receipts. Concurrent cases are isolated."""
    receipts = []
    token = _attempts.set(receipts)
    try:
        yield receipts
    finally:
        _attempts.reset(token)


def _receipt(response, price):
    usage = response.usage
    result = {"status": "UNKNOWN"}
    if (
        not isinstance(usage, ModelUsage)
        or usage.input_tokens + usage.output_tokens != usage.total_tokens
    ):
        return result
    result.update(status="UNPRICED", usage=asdict(usage))
    if price is not None and (response.provider, response.model) == (price.provider, price.model):
        quote = price_aggregate_usage(
            price,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )
        if quote.amount is not None and quote.amount.is_finite() and quote.amount >= 0:
            result.update(
                status="PRICED",
                pricing_hash=price.content_hash,
                cost_amount=str(quote.amount),
                cost_currency=quote.currency,
            )
    return result


class _MeteredGateway:
    def __init__(self, gateway, price, receipts, frozen_plan):
        self.frozen_plan = frozen_plan
        self.gateway = gateway
        self.price = price
        self.receipts = receipts

    async def generate_resolved(self, context, plan, request):
        from packages.agent_runtime.context_budget import (
            ContextBudgetConfig,
            ContextBudgetPolicy,
            ContextCategory,
        )
        from packages.model_gateway.gateway import capture_rejected_model_responses

        # The legacy frozen Judge projection lacks a context window. Constrain
        # it locally and refuse clipped evidence instead of judging a fragment.
        # A generic task-policy floor must not exceed the frozen answer budget.
        plan = self.frozen_plan
        primary = plan.primary
        if primary.capabilities.max_context_tokens is None:
            primary = replace(
                primary, capabilities=replace(primary.capabilities, max_context_tokens=8192)
            )
            plan = replace(plan, primary=primary)
        admission = ContextBudgetPolicy(
            plan, config=ContextBudgetConfig(reserved_output_tokens=primary.max_tokens)
        ).admit(
            request.messages,
            categories=(ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK),
        )
        if admission.messages != request.messages:
            raise ValueError("Judge input exceeds the frozen context budget")
        with capture_rejected_model_responses() as rejected:
            try:
                response = await self.gateway.generate_resolved(context, plan, request)
            except BaseException:
                # In particular, an empty completion may have consumed tokens
                # before the non-thinking fallback starts a second attempt.
                if not rejected:
                    self.receipts.append({"status": "UNKNOWN"})
                raise
            finally:
                self.receipts.extend(_receipt(attempt, self.price) for attempt in rejected)
        self.receipts.append(_receipt(response, self.price))
        return response


def meter_gateway(gateway, price, frozen_plan):
    receipts = _attempts.get()
    return gateway if receipts is None else _MeteredGateway(gateway, price, receipts, frozen_plan)


def combine_judge_billing(case):
    receipts = case.observation.get(KEY)
    if not receipts:
        return case
    totals = {}
    for name in ("input_tokens", "output_tokens", "cached_tokens", "total_tokens"):
        values = [getattr(case, name), *(r.get("usage", {}).get(name) for r in receipts)]
        totals[name] = sum(values) if all(type(v) is int and v >= 0 for v in values) else None
    tokens_complete = (
        case.aggregate_tokens_complete
        if case.aggregate_tokens_complete is not None
        else case.aggregate_billing_complete
    ) and totals["total_tokens"] is not None
    amount = case.cost_amount
    for receipt in receipts:
        try:
            extra = Decimal(receipt["cost_amount"])
            if (
                amount is None
                or not case.cost_currency
                or receipt["cost_currency"] != case.cost_currency
                or not extra.is_finite()
                or extra < 0
            ):
                amount = None
                break
            amount += extra
        except (KeyError, InvalidOperation, ValueError, TypeError):
            amount = None
            break
    currency = case.cost_currency if amount is not None else None
    return replace(
        case,
        **totals,
        cost_amount=amount,
        cost_currency=currency,
        aggregate_tokens_complete=tokens_complete,
        aggregate_billing_complete=case.aggregate_billing_complete and amount is not None,
        observation={
            **case.observation,
            "total_tokens": totals["total_tokens"],
            "cost_amount": str(amount) if amount is not None else None,
            "cost_currency": currency,
        },
    )
