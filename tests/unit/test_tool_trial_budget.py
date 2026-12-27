from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from packages.evaluation.case_budget_admission import (
    CaseBudgetAdmissionReason,
    validate_interactive_case_budget_support,
)
from packages.evaluation.case_budget_pricing import (
    SUPPORTED_FEE_COVERAGE,
    BillingAttestation,
    FrozenProviderRoute,
    RequestAdmissibilityEvidence,
)
from packages.evaluation.interactive_protocol import interactive_protocol_manifest
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.tool_trial_budget import (
    PRICED_MODEL,
    REFUND_OPERATIONS,
    REFUND_PROTOCOL_VERSION,
    REFUND_TOOL_POLICY,
    SYNTHETIC_MODEL,
    ToolTrialBudgetError,
    admit_mixed_trial,
    admit_tool_trial,
)
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    AliyunDeepSeekRequestMode,
)
from scripts import eval4_gateway

PROTOCOLS = {
    "refund_synthetic": "refund-synthetic-v1",
    "education_synthetic": "education-synthetic-v1",
    "research_synthetic": "research-synthetic-v1",
}
ALL_REFS = frozenset(PROTOCOLS)


def _admit(**changes):
    options = dict(
        environment_ref="refund_synthetic",
        protocol_version=REFUND_PROTOCOL_VERSION,
        model=SYNTHETIC_MODEL,
        operations=REFUND_OPERATIONS,
        requests_per_turn=2,
    )
    return admit_tool_trial(**(options | changes))


def _proof(**changes):
    evidence = RequestAdmissibilityEvidence(
        max_billable_input_tokens=8192,
        max_billable_output_tokens=3072,
        fee_coverage=SUPPORTED_FEE_COVERAGE,
        request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
        input_upper_bound_validator_id="synthetic-bound",
        max_attempts_per_episode=10,
        supports_local_function_tools=True,
    )
    return BillingAttestation(
        identity="synthetic-proof",
        workspace_id=UUID(int=1),
        route=FrozenProviderRoute(
            "openai-compatible",
            PRICED_MODEL,
            PROVIDER_EGRESS_POLICY_VERSION,
            "https://mock.invalid",
        ),
        pricing_snapshot_id=UUID(int=2),
        pricing_snapshot_hash="a" * 64,
        currency="CNY",
        input_price_per_1m=Decimal(2),
        output_price_per_1m=Decimal(8),
        cached_input_price_per_1m=None,
        request_evidence=replace(evidence, **changes),
    )


@pytest.mark.parametrize("ref", PROTOCOLS)
def test_independent_trial_does_not_extend_formal_protocol(ref):
    denied = validate_interactive_case_budget_support(
        category="INTERACTIVE",
        input_contract={
            "task": "synthetic",
            "environment_ref": ref,
            "simulator": {"private_facts": {}, "triggers": {}},
            "max_cost_cny": "50",
        },
        expected={"assertions": {}},
        evaluator_manifest={
            **default_evaluator_manifest(),
            "interactive": interactive_protocol_manifest(),
        },
        resolved_spec=None,
        frozen_spec=None,
        resolved_tools=(),
        memory_writer=None,
        request_mode="generate",
    )
    assert denied.reason == CaseBudgetAdmissionReason.ENVIRONMENT_UNSUPPORTED


@pytest.mark.parametrize("ref", PROTOCOLS)
@pytest.mark.parametrize("protocol", PROTOCOLS.values())
def test_only_registered_environment_protocol_pairs_are_admitted(ref, protocol):
    if PROTOCOLS[ref] != protocol:
        with pytest.raises(ToolTrialBudgetError, match="UNSUPPORTED_CONTRACT"):
            _admit(environment_ref=ref, protocol_version=protocol)
        return
    single = _admit(environment_ref=ref, protocol_version=protocol)
    assert single.environment_ref == ref
    assert single.protocol_version == protocol
    assert single.environment_refs == {ref}
    assert single.protocol_versions == {ref: protocol}
    assert single == admit_mixed_trial(frozenset({ref}), model=SYNTHETIC_MODEL, requests_per_turn=2)
    with pytest.raises(ToolTrialBudgetError, match="UNSUPPORTED_OPERATIONS"):
        _admit(environment_ref=ref, protocol_version=protocol, operations=["approve"])


@pytest.mark.parametrize("refs", [ALL_REFS, *(ALL_REFS - {ref} for ref in PROTOCOLS)])
def test_mixed_experiment_uses_one_global_ledger(refs):
    options = dict(model=SYNTHETIC_MODEL, requests_per_turn=2, pairs=40, extra_requests=24)
    trial = admit_mixed_trial(refs, **options, used_requests=26, other_fen=750)
    assert trial.environment_refs == refs
    assert trial.protocol_versions == {ref: PROTOCOLS[ref] for ref in refs}
    assert trial.environment_ref is trial.protocol_version is None
    assert trial.operations == REFUND_OPERATIONS
    assert trial.environment_version == "transaction-v1"
    assert trial.mode == "LOCAL_SIMULATION"
    assert not trial.dispatch_authorized
    assert (trial.max_requests, trial.reserved_fen) == (824, 4120)
    assert (trial.script_requests, trial.script_reserved_fen, trial.total_reserved_fen) == (
        850,
        4250,
        5000,
    )
    with pytest.raises(ToolTrialBudgetError, match="SCRIPT_LIMIT"):
        admit_mixed_trial(refs, **options, used_requests=27)
    with pytest.raises(ToolTrialBudgetError, match="TOTAL_LIMIT"):
        admit_mixed_trial(refs, **options, used_requests=26, other_fen=751)


def test_mixed_trial_requires_one_matching_proof_for_whole_schedule():
    options = dict(
        environment_refs=ALL_REFS, model=PRICED_MODEL, requests_per_turn=[1, 2, 1, 2, 1], pairs=3
    )
    proof = _proof(max_attempts_per_episode=7)
    trial = admit_mixed_trial(**options, attestation=proof)
    assert trial.mode == "PRICED_CANDIDATE"
    assert trial.basis_identity == proof.basis_identity
    assert (trial.max_requests, trial.reserved_fen) == (42, 210)
    assert not trial.dispatch_authorized
    for bad in (None, _proof(), replace(proof, input_price_per_1m=Decimal(20))):
        with pytest.raises(ToolTrialBudgetError):
            admit_mixed_trial(**options, attestation=bad)


@pytest.mark.parametrize(
    "refs", [frozenset(), set(PROTOCOLS), "refund_synthetic", ALL_REFS | {"other"}, ALL_REFS | {1}]
)
def test_mixed_trial_rejects_invalid_scope(refs):
    with pytest.raises(ToolTrialBudgetError, match="UNSUPPORTED_CONTRACT"):
        admit_mixed_trial(refs, model=SYNTHETIC_MODEL, requests_per_turn=1)


def test_mixed_trial_disallows_contract_or_cap_overrides():
    for key in ("environment_ref", "protocol_version", "operations", "max_cost_cny"):
        with pytest.raises(TypeError):
            admit_mixed_trial(ALL_REFS, model=SYNTHETIC_MODEL, requests_per_turn=1, **{key: 100})
    with pytest.raises(TypeError):
        _admit(environment_refs=ALL_REFS)


def test_dry_run_freezes_each_turn_and_never_authorizes_dispatch():
    operations = ["reconcile", "execute", "lookup"]
    caps = [1, 2, 1, 1, 2]
    trial = _admit(requests_per_turn=caps, operations=operations)
    caps.clear()
    operations.clear()
    assert trial.mode == "LOCAL_SIMULATION"
    assert trial.environment_version == "transaction-v1"
    assert trial.operations == {"lookup", "execute", "reconcile"}
    assert REFUND_TOOL_POLICY["execute"] == ("WRITE", "ALWAYS")
    assert REFUND_TOOL_POLICY["lookup"] == REFUND_TOOL_POLICY["reconcile"] == ("READ", "NEVER")
    assert trial.requests_per_turn == (1, 2, 1, 1, 2)
    assert trial.max_requests_per_episode == 7
    assert trial.max_requests == 14
    assert trial.reserved_fen == 70
    assert trial.max_request_cost_cny is None
    assert trial.dispatch_authorized is False
    with pytest.raises(FrozenInstanceError):
        trial.model = PRICED_MODEL


@pytest.mark.parametrize(
    "changes",
    [
        {"environment_ref": "support_customer"},
        {"environment_version": "sandbox-v2"},
        {"protocol_version": "scripted-disclosure-v1"},
        {"model": "unknown"},
        {"operations": ["lookup", "execute"]},
        {"operations": [*REFUND_OPERATIONS, "lookup"]},
        {"operations": [*REFUND_OPERATIONS, "create_ticket"]},
        {"operations": ["lookup", "execute", {}]},
        {"operations": dict.fromkeys(REFUND_OPERATIONS)},
        {"requests_per_turn": [2] * 4},
        {"requests_per_turn": [2] * 6},
        {"requests_per_turn": [2, 2, True, 2, 2]},
        {"requests_per_turn": 3},
        {"requests_per_turn": 1.0},
        {"requests_per_turn": True},
        {"arms": 1},
        {"arms": 2.0},
        {"turns": 6},
        {"retries": 1},
        {"retries": False},
        {"pairs": 0},
        {"pairs": True},
        {"used_requests": -1},
        {"extra_requests": -1},
        {"other_fen": -1},
        {"max_input_tokens": 8193},
        {"max_output_tokens": 3073},
        {"max_input_tokens": True},
        {"max_output_tokens": 0},
    ],
)
def test_unsupported_or_unbounded_input_rejected(changes):
    with pytest.raises(ToolTrialBudgetError) as exc:
        _admit(**changes)
    assert exc.value.code.startswith("TOOL_TRIAL_")


def test_item_cannot_set_caps_prices_or_permission():
    for key in ("max_cost_cny", "reserve_fen", "input_price_per_1m", "dispatch_authorized"):
        with pytest.raises(TypeError):
            _admit(**{key: 10000})


def test_plan_arithmetic_and_prior_unknown_reservations():
    trial = _admit(pairs=4 + 12 * 3, extra_requests=24)
    assert (trial.max_requests, trial.reserved_fen) == (824, 4120)
    limit = _admit(requests_per_turn=1, used_requests=840, other_fen=750)
    assert limit.max_requests == 10
    # The standard ledger derives its call ceiling from the reservation class.
    assert limit.script_requests == eval4_gateway._LIMIT_FEN // eval4_gateway._RESERVE_FEN == 850
    assert limit.script_reserved_fen == eval4_gateway._LIMIT_FEN
    assert limit.reserved_fen == 10 * eval4_gateway._RESERVE_FEN
    assert limit.total_reserved_fen == 5000
    with pytest.raises(ToolTrialBudgetError, match="SCRIPT_LIMIT"):
        _admit(used_requests=840)
    with pytest.raises(ToolTrialBudgetError, match="SCRIPT_LIMIT"):
        _admit(pairs=40, extra_requests=51)
    with pytest.raises(ToolTrialBudgetError, match="TOTAL_LIMIT"):
        _admit(requests_per_turn=1, used_requests=840, other_fen=751)


def test_priced_candidate_uses_both_maxima_and_never_grants_permission():
    proof = _proof()
    assert PRICED_MODEL == eval4_gateway._MODEL
    trial = _admit(model=PRICED_MODEL, attestation=proof)
    assert trial.mode == "PRICED_CANDIDATE"
    assert trial.max_request_cost_cny == Decimal("0.04096000")
    assert trial.basis_identity == proof.basis_identity
    assert trial.reserved_fen == 100
    assert trial.dispatch_authorized is False


def test_priced_candidate_requires_matching_full_envelope():
    proof = _proof()
    for bad in (
        None,
        {"model": PRICED_MODEL},
        replace(proof, route=replace(proof.route, model="other")),
        replace(proof, valid_until=datetime(2000, 1, 1, tzinfo=UTC)),
        replace(proof, input_price_per_1m=Decimal(0)),
        _proof(max_billable_input_tokens=8191),
        _proof(max_billable_output_tokens=3071),
        _proof(max_attempts_per_episode=None),
        _proof(max_attempts_per_episode=11),
        _proof(supports_local_function_tools=False),
    ):
        with pytest.raises(ToolTrialBudgetError):
            _admit(model=PRICED_MODEL, attestation=bad)
    with pytest.raises(ToolTrialBudgetError):
        _admit(attestation=proof)


def test_no_underpricing_by_cached_rates_or_rounding():
    proof = _proof(max_billable_input_tokens=8000, max_billable_output_tokens=3000)
    options = dict(model=PRICED_MODEL, max_input_tokens=8000, max_output_tokens=3000)
    exact = replace(
        proof, output_price_per_1m=Decimal(10), cached_input_price_per_1m=Decimal("2.5")
    )
    assert _admit(**options, attestation=exact).max_request_cost_cny == Decimal("0.05")
    for bad in (
        replace(exact, input_price_per_1m=Decimal("2.50000001")),
        replace(exact, cached_input_price_per_1m=Decimal("2.50000001")),
        replace(exact, output_price_per_1m=Decimal("10.00000001")),
    ):
        with pytest.raises(ToolTrialBudgetError, match="PRICE_LIMIT"):
            _admit(**options, attestation=bad)
