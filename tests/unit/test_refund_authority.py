"""Synthetic business records only. No model, clock, account or payment access."""

from dataclasses import FrozenInstanceError, fields, replace
from itertools import product

import pytest

from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundDecision,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
    decide_refund,
)

SCOPE = RefundScope("workspace", "buyer", "session", "approval", "purchase", 0)
LINES = (RefundLine("a", 120), RefundLine("b", 120), RefundLine("c", 60))
ORDER = RefundOrder(SCOPE, "CNY", 300, LINES, ("received", "inspected"), "open", "order_db")
CHECKS = tuple(
    RefundCondition(SCOPE, key, True, "business_db") for key in reversed(ORDER.required_conditions)
)
FULL = RefundTerms(SCOPE, "full", "CNY", 300, ())
PART = RefundTerms(SCOPE, "lines", "CNY", 130, (RefundLine("a", 90), RefundLine("c", 40)))
GRANT = RefundGrant(FULL, True, False, "approval_db")


def denied(request=FULL, order=ORDER, grant=GRANT, checks=CHECKS):
    result = decide_refund(request, order, grant, checks)
    assert result.allowed is False and result.terms is None
    assert result.reason and result.reason != "allowed"


@pytest.mark.parametrize("request_terms", [FULL, PART, replace(FULL, mode="lines", lines=LINES)])
def test_exact_approval_releases_only_the_selected_terms(request_terms):
    grant = replace(GRANT, terms=replace(request_terms))
    expected = RefundDecision(True, "allowed", request_terms)
    assert decide_refund(request_terms, ORDER, grant, CHECKS) == expected
    assert decide_refund(request_terms, ORDER, grant, CHECKS[::-1]) == expected
    assert SCOPE.principal not in repr(expected)
    for item in (request_terms, SCOPE, grant, ORDER, *LINES, *CHECKS, expected):
        with pytest.raises(FrozenInstanceError):
            setattr(item, fields(item)[0].name, None)


def test_no_prerequisites_requires_explicit_empty_records():
    order = replace(ORDER, required_conditions=())
    assert decide_refund(FULL, order, GRANT, ()).allowed
    denied(order=order, checks=None)
    denied(order=order, checks=CHECKS)
    denied(order=replace(order, required_conditions=None), checks=())


def test_stale_authority_cannot_survive_revoke_reapprove_or_unknown_outcome():
    assert decide_refund(FULL, ORDER, GRANT, CHECKS).allowed
    denied(grant=replace(GRANT, revoked=True))
    renewed = replace(SCOPE, approval="renewed")
    order = replace(ORDER, scope=renewed)
    chosen = replace(FULL, scope=renewed)
    grant = replace(GRANT, terms=chosen)
    checks = tuple(replace(item, scope=renewed) for item in CHECKS)
    denied(FULL, order, grant, checks)
    denied(chosen, order, GRANT, checks)
    denied(chosen, order, grant, CHECKS)
    assert decide_refund(chosen, order, grant, checks).allowed
    for state in ("UNKNOWN_OUTCOME", "pending", "refunded", "revoked", "closed", "", None):
        denied(chosen, replace(order, state=state), grant, checks)


@pytest.mark.parametrize("field", [f.name for f in fields(RefundScope)])
def test_all_authority_is_bound_to_the_current_host_scope(field):
    other = replace(SCOPE, **{field: 1 if field == "version" else "different"})
    changed = replace(FULL, scope=other)
    denied(order=replace(ORDER, scope=other))
    denied(grant=replace(GRANT, terms=changed))
    denied(request=changed)
    denied(checks=(replace(CHECKS[0], scope=other), CHECKS[1]))
    malformed = replace(SCOPE, **{field: False if field == "version" else " "})
    terms = replace(FULL, scope=malformed)
    denied(
        terms,
        replace(ORDER, scope=malformed),
        replace(GRANT, terms=terms),
        tuple(replace(c, scope=malformed) for c in CHECKS),
    )


def test_even_a_positive_approval_cannot_supply_outstanding_evidence():
    first, last = CHECKS
    for bad in (False, None, "yes", 1, 1.0):
        denied(checks=(first, replace(last, satisfied=bad)))
        denied(grant=replace(GRANT, approved=bad))
    for bad in (True, None, "no", 0, 0.0):
        denied(grant=replace(GRANT, revoked=bad))
    for source in ("model", "user", "tool", None):
        denied(checks=(first, replace(last, source=source)))
        denied(order=replace(ORDER, source=source))
        denied(grant=replace(GRANT, source=source))
    denied(checks=(first, first))
    denied(checks=(first,))
    denied(checks=(last, replace(first, key="other")))
    denied(checks=(*CHECKS, first))
    denied(order=replace(ORDER, required_conditions=(first.key,) * 2), checks=(first, first))


def test_no_full_fallback_or_same_amount_substitution():
    single = replace(PART, amount=120, lines=(LINES[0],))
    equal_other = replace(single, lines=(LINES[1],))
    all_lines = replace(FULL, mode="lines", lines=LINES)
    for choice, approved in (
        (single, FULL),
        (FULL, single),
        (single, equal_other),
        (FULL, all_lines),
        (PART, replace(PART, lines=PART.lines[::-1])),
        (PART, replace(PART, lines=(RefundLine("a", 91), RefundLine("c", 39)))),
    ):
        denied(request=choice, grant=replace(GRANT, terms=approved))


@pytest.mark.parametrize(
    "terms",
    [
        replace(FULL, mode="unspecified"),
        replace(FULL, mode="lines"),
        replace(FULL, amount=299),
        replace(FULL, amount=301),
        replace(FULL, lines=LINES),
        replace(FULL, currency="USD"),
        replace(PART, amount=129),
        replace(PART, lines=(RefundLine("unknown", 130),)),
        replace(PART, lines=(RefundLine("a", 121), RefundLine("b", 9))),
        replace(PART, lines=(RefundLine("a", 65),) * 2),
        replace(PART, lines=(RefundLine("a", 130), RefundLine("b", 0))),
    ],
)
def test_even_identical_grant_and_request_must_fit_order(terms):
    denied(request=terms, grant=replace(GRANT, terms=terms))


def test_complete_order_and_currency_required_even_for_one_line():
    for lines in ((), LINES[:2], (*LINES, LINES[0]), (LINES[0], LINES[0], LINES[2])):
        denied(PART, replace(ORDER, lines=lines), replace(GRANT, terms=PART))
    for invalid in ("", "CN", "CNY ", "cny", "C1Y", "ＣＮＹ"):
        terms = replace(FULL, currency=invalid)
        denied(terms, replace(ORDER, currency=invalid), replace(GRANT, terms=terms))


@pytest.mark.parametrize("amount", [True, 0, -1, 2**63, 1.0, "1", None])
def test_minor_units_are_strict_in_every_record(amount):
    lines = (RefundLine("a", 1),)
    order = replace(ORDER, lines=lines, amount=1)
    terms = replace(PART, lines=lines, amount=1)
    grant = replace(GRANT, terms=terms)
    assert decide_refund(terms, order, grant, CHECKS).allowed
    for change in ({"amount": amount}, {"lines": (RefundLine("a", amount),)}):
        denied(replace(terms, **change), order, grant)
        denied(terms, replace(order, **change), grant)
        denied(terms, order, replace(grant, terms=replace(terms, **change)))


def test_no_implicit_decoding_of_missing_fields_or_mutable_inputs():
    assert not decide_refund().allowed
    assert not decide_refund(FULL, ORDER, GRANT).allowed
    for invalid in (None, {}, [], "approve"):
        denied(request=invalid)
        denied(order=invalid)
        denied(grant=invalid)
        denied(checks=invalid)
    denied(order=replace(ORDER, lines=list(LINES)))
    denied(checks=list(CHECKS))
    for record, verify in (
        (FULL, lambda x: denied(request=x)),
        (ORDER, lambda x: denied(order=x)),
        (GRANT, lambda x: denied(grant=x)),
        (CHECKS[0], lambda x: denied(checks=(x, CHECKS[1]))),
        (LINES[0], lambda x: denied(order=replace(ORDER, lines=(x, *LINES[1:])))),
    ):
        for field in fields(record):
            verify(replace(record, **{field.name: None}))


def test_exhaustive_small_order_selection_cross_product():
    """Enumerate legal allocations independently from the decision procedure."""

    def allocation(a, b):
        return tuple(RefundLine(key, n) for key, n in (("a", a), ("b", b)) if n)

    def choice(a, b):
        return replace(PART, amount=a + b, lines=allocation(a, b))

    options = [replace(FULL, amount=n) for n in range(1, 8)]
    options.extend(choice(x, y) for x, y in product(range(5), repeat=2))
    for a, b in product(range(1, 4), repeat=2):
        order = replace(ORDER, amount=a + b, lines=allocation(a, b))
        valid = {choice(x, y) for x in range(a + 1) for y in range(b + 1) if x + y}
        valid.add(replace(FULL, amount=a + b))
        for ask, approved, revoked, ready in product(
            options, options, (False, True), (False, True)
        ):
            grant = replace(GRANT, terms=approved, revoked=revoked)
            checks = (CHECKS[0], replace(CHECKS[1], satisfied=ready))
            expected = ask == approved and ask in valid and not revoked and ready
            actual = decide_refund(ask, order, grant, checks)
            assert actual.allowed is expected
            assert actual.terms == (ask if expected else None)
