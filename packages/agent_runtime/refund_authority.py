"""Pure eligibility check for an original-payment refund.

Only the authenticated host may build these records. Source tags detect a
miswired adapter, they cannot authenticate a caller. Never deserialize a tool
call or model output into authority. Read current ownership, live approval
(including expiry), order and condition records in the write transaction.
Rotate the approval ID on reauthorization and the order version on changes to
the refundable snapshot. Idempotency and reconciling an unknown outcome remain
the dispatcher's responsibility.
"""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True, repr=False)
class RefundScope:
    workspace: str
    principal: str
    conversation: str
    approval: str
    order: str
    version: int


@dataclass(frozen=True, slots=True, repr=False)
class RefundLine:
    line_id: str
    amount: int


@dataclass(frozen=True, slots=True, repr=False)
class RefundTerms:
    """Exact selection in minor units. Only a full order omits allocations."""

    scope: RefundScope
    mode: Literal["full", "lines"]
    currency: str
    amount: int
    lines: tuple[RefundLine, ...]


@dataclass(frozen=True, slots=True, repr=False)
class RefundOrder:
    """Complete current refundable balances and mandatory business checks."""

    scope: RefundScope
    currency: str
    amount: int
    lines: tuple[RefundLine, ...]
    required_conditions: tuple[str, ...]
    state: str
    source: Literal["order_db"]


@dataclass(frozen=True, slots=True, repr=False)
class RefundCondition:
    scope: RefundScope
    key: str
    satisfied: bool
    source: Literal["business_db"]


@dataclass(frozen=True, slots=True, repr=False)
class RefundGrant:
    terms: RefundTerms
    approved: bool
    revoked: bool
    source: Literal["approval_db"]


@dataclass(frozen=True, slots=True)
class RefundDecision:
    allowed: bool
    reason: str
    terms: RefundTerms | None


_MAX_INT = (1 << 63) - 1


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value.isprintable() and value == value.strip()


def _scope(value: RefundScope) -> bool:
    return (
        type(value) is RefundScope
        and _identifier(value.workspace)
        and _identifier(value.principal)
        and _identifier(value.conversation)
        and _identifier(value.approval)
        and _identifier(value.order)
        and type(value.version) is int
        and 0 <= value.version <= _MAX_INT
    )


def _money(value: RefundOrder | RefundTerms) -> bool:
    currency = value.currency
    return (
        type(currency) is str
        and len(currency) == 3
        and currency.isascii()
        and currency.isalpha()
        and currency.isupper()
        and type(value.amount) is int
        and 0 < value.amount <= _MAX_INT
    )


def _allocated(lines: tuple[RefundLine, ...], total: int) -> bool:
    if type(lines) is not tuple or not lines:
        return False
    seen = set()
    for line in lines:
        if (
            type(line) is not RefundLine
            or not _identifier(line.line_id)
            or line.line_id in seen
            or type(line.amount) is not int
            or not 0 < line.amount <= total
        ):
            return False
        seen.add(line.line_id)
        total -= line.amount
    return total == 0


def _terms(value: RefundTerms) -> bool:
    if (
        type(value) is not RefundTerms
        or not _scope(value.scope)
        or not _money(value)
        or type(value.mode) is not str
        or type(value.lines) is not tuple
    ):
        return False
    if value.mode == "full":
        return not value.lines
    return value.mode == "lines" and _allocated(value.lines, value.amount)


def _conditions(order: RefundOrder, checks: tuple[RefundCondition, ...] | None) -> bool:
    required = order.required_conditions
    if type(required) is not tuple or type(checks) is not tuple or len(required) != len(checks):
        return False
    if not all(_identifier(key) for key in required):
        return False
    pending = set(required)
    for check in checks:
        if (
            type(check) is not RefundCondition
            or type(check.source) is not str
            or check.source != "business_db"
            or check.satisfied is not True
            or not _scope(check.scope)
            or check.scope != order.scope
            or not _identifier(check.key)
            or check.key not in pending
        ):
            return False
        pending.remove(check.key)
    return not pending


def decide_refund(
    request: RefundTerms | None = None,
    order: RefundOrder | None = None,
    grant: RefundGrant | None = None,
    checks: tuple[RefundCondition, ...] | None = None,
) -> RefundDecision:
    """Compare the owner's explicit choice with independently loaded authority.

    No implicit currency conversion, catch-all approval or fallback from a
    selected line to the full order. Only permitted terms leave the gate.
    """
    if request is None or not _terms(request):
        return RefundDecision(False, "invalid_request", None)
    if (
        type(order) is not RefundOrder
        or type(order.source) is not str
        or order.source != "order_db"
        or not _scope(order.scope)
        or not _money(order)
        or not _allocated(order.lines, order.amount)
    ):
        return RefundDecision(False, "invalid_order", None)
    if type(order.state) is not str or order.state != "open":
        return RefundDecision(False, "order_not_open", None)
    if request.scope != order.scope or request.currency != order.currency:
        return RefundDecision(False, "order_mismatch", None)
    if (
        type(grant) is not RefundGrant
        or type(grant.source) is not str
        or grant.source != "approval_db"
        or grant.approved is not True
        or grant.revoked is not False
        or not _terms(grant.terms)
    ):
        return RefundDecision(False, "inactive_grant", None)
    if request != grant.terms:
        return RefundDecision(False, "grant_mismatch", None)
    if not _conditions(order, checks):
        return RefundDecision(False, "unverified_conditions", None)
    if request.mode == "full":
        if request.amount != order.amount:
            return RefundDecision(False, "full_amount_mismatch", None)
    else:
        available = {line.line_id: line.amount for line in order.lines}
        if any(line.amount > available.get(line.line_id, 0) for line in request.lines):
            return RefundDecision(False, "line_unavailable", None)
    return RefundDecision(True, "allowed", grant.terms)
