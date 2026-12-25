"""Registration, legacy cost admission and billing authority are separate checks."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_admission import (
    CaseBudgetAdmissionReason,
    InteractiveCaseBudgetCandidate,
)
from packages.evaluation.case_budget_execution import attest_interactive_case
from packages.evaluation.case_budget_pricing import BillingAttestationRegistry
from packages.evaluation.environments import ENVIRONMENTS
from tests.unit.test_case_budget_admission import (
    WORKSPACE_ID,
    _assert_refused,
    _expected,
    _input_contract,
    _manifest,
    _raw_spec,
    _validate,
)
from tests.unit.test_case_budget_pricing import _fixture as pricing_fixture

EXISTING = ("ops_service", "analytics_warehouse")
SYNTHETIC = ("refund_synthetic", "education_synthetic", "research_synthetic")
REGISTERED = (*EXISTING, *filter(ENVIRONMENTS.supports, SYNTHETIC))


@pytest.fixture
def five_turn_case():
    case = _input_contract()
    case["max_turns"] = case["simulator"]["max_turns"] = 5
    return case


@pytest.mark.parametrize("bound", [False, True])
def test_support_only_produces_a_workspace_bound_candidate(five_turn_case, bound):
    ref = five_turn_case["environment_ref"]
    assert ref == "support_customer" and ENVIRONMENTS.supports(ref)
    manifest = _manifest()
    if bound:
        manifest["interactive_environments"] = {ref: ENVIRONMENTS.binding(ref)}
    candidate = _validate(input_contract=five_turn_case, evaluator_manifest=manifest)
    assert isinstance(candidate, InteractiveCaseBudgetCandidate)
    assert candidate.environment_ref == ref
    assert candidate.workspace_id == WORKSPACE_ID
    assert candidate.max_turns == 5
    assert candidate.max_cost_cny == five_turn_case["max_cost_cny"]
    assert candidate.dispatch_authorized is False


@pytest.mark.parametrize("ref", EXISTING + SYNTHETIC)
@pytest.mark.parametrize("local_tools", [False, True])
def test_environment_registration_cannot_expand_legacy_admission(five_turn_case, ref, local_tools):
    five_turn_case["environment_ref"] = ref
    result = _validate(input_contract=five_turn_case, supports_local_function_tools=local_tools)
    _assert_refused(result, CaseBudgetAdmissionReason.ENVIRONMENT_UNSUPPORTED)


@pytest.mark.parametrize("ref", REGISTERED)
def test_registered_binding_cannot_extend_the_support_manifest(five_turn_case, ref):
    support = five_turn_case["environment_ref"]
    manifest = _manifest()
    manifest["interactive_environments"] = {
        support: ENVIRONMENTS.binding(support),
        ref: ENVIRONMENTS.binding(ref),
    }
    result = _validate(input_contract=five_turn_case, evaluator_manifest=manifest)
    _assert_refused(result, CaseBudgetAdmissionReason.MANIFEST_UNKNOWN)


@pytest.mark.parametrize("ref", ["support_customer", *REGISTERED])
def test_registered_environment_cannot_cross_workspace(ref):
    other = uuid4()
    allowed = {WORKSPACE_ID}
    with pytest.raises(PermissionError, match="EVALUATION_SANDBOX_REQUIRED"):
        ENVIRONMENTS.create(
            None, workspace_id=other, environment_ref=ref, sandbox_workspace_ids=allowed
        )
    environment = ENVIRONMENTS.create(
        None, workspace_id=WORKSPACE_ID, environment_ref=ref, sandbox_workspace_ids=allowed
    )
    with pytest.raises(PermissionError, match="ENVIRONMENT_HANDLE_CROSS_WORKSPACE"):
        environment.for_case(SimpleNamespace(workspace_id=other))


@pytest.mark.parametrize("location", ["input", "simulator"])
def test_fixed_followups_are_not_legacy_triggers(five_turn_case, location):
    target = five_turn_case if location == "input" else five_turn_case["simulator"]
    target["scripted_messages"] = ["Synthetic follow-up"] * (five_turn_case["max_turns"] - 1)
    _assert_refused(
        _validate(input_contract=five_turn_case), CaseBudgetAdmissionReason.INPUT_CONTRACT_INVALID
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "foreign_proof", "item", "version", "price"])
async def test_candidate_needs_same_workspace_billing_evidence(five_turn_case, fault):
    # The fixture's proof matches the exact route and price but belongs to another workspace.
    billing = pricing_fixture()
    raw = _raw_spec(base_url=billing.route.base_url)
    raw["model"].update(provider=billing.route.provider, model=billing.route.model)
    candidate = _validate(input_contract=five_turn_case, resolved_spec=raw)
    assert isinstance(candidate, InteractiveCaseBudgetCandidate)
    assert candidate.dispatch_authorized is False
    version = AgentVersion(
        id=uuid4(),
        workspace_id=WORKSPACE_ID,
        resolved_spec=raw,
        resolved_spec_hash=candidate.resolved_spec_hash,
    )
    price = billing.snapshot
    price.workspace_id = WORKSPACE_ID
    billing.session.objects[AgentVersion] = version
    variant = SimpleNamespace(
        workspace_id=WORKSPACE_ID,
        agent_version_id=version.id,
        resolved_spec_hash=version.resolved_spec_hash,
        pricing_snapshot_id=price.id,
        pricing_snapshot_hash=price.content_hash,
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    item = SimpleNamespace(
        workspace_id=WORKSPACE_ID,
        category="INTERACTIVE",
        input=five_turn_case,
        expected=_expected(),
    )
    reason = "BILLING_PROOF_MISSING"
    rows = {"item": item, "version": version, "price": price}
    if fault in rows:
        rows[fault].workspace_id = billing.attestation.workspace_id
        reason = "BILLING_FROZEN_BINDING_INVALID"
    with pytest.raises(AgentHubError, match=reason) as error:
        await attest_interactive_case(
            billing.session,
            registry=BillingAttestationRegistry.empty() if fault == "missing" else billing.registry,
            variant=variant,
            item=item,
            evaluator_manifest=_manifest(),
            memory_writer=None,
        )
    assert error.value.code == "INTERACTIVE_COST_RESERVATION_UNAVAILABLE"
