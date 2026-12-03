import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.evaluation.case_budget_pricing import (
    CaseBudgetPricingError,
    conservative_case_attempt_maximum,
)
from packages.evaluation.experiments import ExperimentService
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    StructuredOutputSchema,
)
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from scripts.enable_support_pilot_budget import replace_metered_proof


def contract(**changes):
    return {
        "workspace_id": "10000000-0000-4000-8000-000000000001",
        "pricing_snapshot_id": "20000000-0000-4000-8000-000000000002",
        "pricing_snapshot_hash": "a" * 64,
        "provider": "openai-compatible",
        "model": "synthetic-text-v1",
        "base_url": "https://billing-fixture.invalid/v1",
        "currency": "CNY",
        "input_price_per_1m": "2.0",
        "output_price_per_1m": "8.0",
        "cached_input_price_per_1m": None,
        "review_reference": "Synthetic tariff and framing contract for tests",
        "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "billing_terms": "text_tokens_only_including_failed_requests_v1",
        "request_mode": "provider_default",
        "max_billable_input_tokens": 14,
        "max_billable_output_tokens": 8,
        "input_bound": "utf8_bytes_plus_attested_framing_v1",
        "tokens_per_utf8_byte": 1,
        "tokens_per_message": 2,
        "tokens_per_request": 3,
        **changes,
    }


def load(tmp_path, *entries):
    path = tmp_path / "billing.json"
    path.write_text(json.dumps({"schema_version": 1, "contracts": entries}), encoding="utf-8")
    return load_case_budget_registry(path)


@pytest.mark.asyncio
async def test_narrowed_pilot_proof_keeps_old_basis_and_funds_sample_batch(tmp_path, monkeypatch):
    original = contract(max_billable_input_tokens=1_048_576, max_billable_output_tokens=393_216)
    narrowed = {
        **original,
        "max_billable_input_tokens": 16_000,
        "max_billable_output_tokens": 2_000,
        "max_attempts_per_episode": 3,
    }
    registry = load(tmp_path, original, narrowed)
    proofs = [registry.get(identity) for identity in registry.attestation_ids]
    old, new = sorted(proofs, key=conservative_case_attempt_maximum, reverse=True)
    assert old is not None and new is not None
    assert conservative_case_attempt_maximum(new) == Decimal("0.048")
    assert conservative_case_attempt_maximum(
        new
    ) * new.request_evidence.max_attempts_per_episode * 96 == Decimal("13.824")
    root = SupportPilotBudget(
        workspace_id=old.workspace_id,
        attestation_id=old.identity,
        metered_basis=old.basis_identity,
        metered_input_rate=old.input_price_per_1m,
        metered_output_rate=old.output_price_per_1m,
        prior_metered_bases=[],
    )
    session = AsyncMock()
    session.scalar.return_value = object()
    with pytest.raises(ValueError, match="already exposed"):
        await replace_metered_proof(session, root, new, expected=old.identity)
    session.scalar.return_value = None
    await replace_metered_proof(session, root, new, expected=old.identity)
    assert root.attestation_id == new.identity
    assert root.prior_metered_bases == [old.basis_identity]
    with pytest.raises(ValueError, match="expected active"):
        await replace_metered_proof(session, root, new, expected=old.identity)
    load(tmp_path, narrowed)
    monkeypatch.setattr(
        "packages.core.config.settings.get_settings",
        lambda: SimpleNamespace(evaluation_case_budget_attestations_path=tmp_path / "billing.json"),
    )
    variant = {
        "pricing_snapshot_id": str(new.pricing_snapshot_id),
        "pricing_snapshot_hash": new.pricing_snapshot_hash,
    }
    experiment = SimpleNamespace(
        workspace_id=root.workspace_id,
        dataset_version_id=root.workspace_id,
        split="HOLDOUT",
        purpose="RELEASE_GATE",
        repetitions=2,
        spec_json={"variants": [variant, variant]},
    )
    session.scalar.return_value = root
    session.scalars.return_value = [
        SimpleNamespace(input={"max_cost_cny": "0.144"}, category="INTERACTIVE") for _ in range(24)
    ]
    session.execute.return_value = []
    await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    experiment.repetitions = 3
    await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    experiment.repetitions = 2
    session.scalars.return_value[0].input["max_cost_cny"] = "0.143"
    with pytest.raises(AgentHubError, match="full coverage"):
        await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)


@pytest.mark.asyncio
async def test_metered_holdout_plan_checks_one_quote_but_keeps_case_fences(tmp_path, monkeypatch):
    narrowed = contract(
        input_price_per_1m="5.242880",
        output_price_per_1m="0",
        max_billable_input_tokens=1_000_000,
        max_billable_output_tokens=1,
        max_attempts_per_episode=3,
    )
    registry = load(tmp_path, narrowed)
    proof = registry.get(registry.attestation_ids[0])
    assert proof is not None
    quote = conservative_case_attempt_maximum(proof)
    assert quote == Decimal("5.242880")
    case_cap = quote * proof.request_evidence.max_attempts_per_episode
    assert case_cap * 96 == Decimal("1509.949440")

    pilot = SupportPilotBudget(
        workspace_id=proof.workspace_id,
        attestation_id=proof.identity,
        metered_basis=proof.basis_identity,
        metered_input_rate=proof.input_price_per_1m,
        metered_output_rate=proof.output_price_per_1m,
        prior_metered_bases=[],
    )
    monkeypatch.setattr(
        "packages.core.config.settings.get_settings",
        lambda: SimpleNamespace(evaluation_case_budget_attestations_path=tmp_path / "billing.json"),
    )
    variant = {
        "pricing_snapshot_id": str(proof.pricing_snapshot_id),
        "pricing_snapshot_hash": proof.pricing_snapshot_hash,
    }
    experiment = SimpleNamespace(
        workspace_id=pilot.workspace_id,
        dataset_version_id=pilot.workspace_id,
        split="HOLDOUT",
        purpose="RELEASE_GATE",
        repetitions=2,
        spec_json={"variants": [variant, variant]},
    )
    items = [
        SimpleNamespace(input={"max_cost_cny": str(case_cap)}, category="INTERACTIVE")
        for _ in range(24)
    ]
    session = AsyncMock()
    session.scalar.return_value = pilot
    session.scalars.return_value = items
    session.execute.return_value = []
    checked_availability = []

    async def capture_available(*args, **kwargs):
        checked_availability.append((kwargs.get("amount", args[-1]), kwargs.get("metered")))

    monkeypatch.setattr(
        "packages.agent_runtime.support_pilot_budget.check_support_pilot_available",
        capture_available,
    )

    await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    assert checked_availability == [(quote, True)]
    await ExperimentService.check_support_pilot_plan(session, experiment, check_available=False)
    assert checked_availability == [(quote, True)]

    items[0].input["max_cost_cny"] = str(case_cap - Decimal("0.00000001"))
    with pytest.raises(AgentHubError, match="full coverage"):
        await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    items[0].input["max_cost_cny"] = str(case_cap)

    experiment.spec_json["variants"][-1]["pricing_snapshot_hash"] = "b" * 64
    with pytest.raises(AgentHubError, match="full coverage"):
        await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    experiment.spec_json["variants"][-1]["pricing_snapshot_hash"] = proof.pricing_snapshot_hash

    pilot.attestation_id = "f" * 64
    with pytest.raises(AgentHubError, match="full coverage"):
        await ExperimentService.check_support_pilot_plan(session, experiment, check_available=True)
    pilot.attestation_id = proof.identity

    pilot.metered_basis = None
    pilot.metered_input_rate = None
    pilot.metered_output_rate = None
    with pytest.raises(AgentHubError, match="stage ceiling"):
        await ExperimentService.check_support_pilot_plan(session, experiment, check_available=False)


def test_binding_and_actual_request_envelope(tmp_path):
    registry = load(tmp_path, contract())
    proof = registry.get(registry.attestation_ids[0])
    assert proof is not None
    binding = dict(
        workspace_id=proof.workspace_id,
        pricing_snapshot_id=proof.pricing_snapshot_id,
        pricing_snapshot_hash=proof.pricing_snapshot_hash,
        route=proof.route,
    )
    assert registry.for_binding(**binding) == proof
    assert registry.for_binding(**(binding | {"workspace_id": UUID(int=0)})) is None
    validator = registry.get_validator(proof)
    assert validator is not None
    messages = (ModelMessage("assistant", "a"), ModelMessage("user", "中abc"))
    assert validator.validate(ModelRequest(messages), max_billable_input_tokens=14)
    assert not validator.validate(
        ModelRequest(messages + (ModelMessage("user", ""),)), max_billable_input_tokens=14
    )
    assert not validator.validate(ModelRequest(messages), max_billable_input_tokens=15)
    assert not validator.validate(
        ModelRequest(messages, response_schema=StructuredOutputSchema("schema", {})),
        max_billable_input_tokens=14,
    )


def test_missing_expired_or_ambiguous_proof_never_matches(tmp_path):
    assert not load_case_budget_registry(None).attestation_ids
    first = contract()
    expired = first | {"valid_until": "2001-01-01T00:00:00Z"}
    registry = load(tmp_path, expired)
    assert registry.get(registry.attestation_ids[0]) is None
    registry = load(tmp_path, first, first | {"tokens_per_message": 4})
    proof = registry.get(registry.attestation_ids[0])
    assert proof is not None
    assert (
        registry.for_binding(
            workspace_id=proof.workspace_id,
            route=proof.route,
            pricing_snapshot_id=proof.pricing_snapshot_id,
            pricing_snapshot_hash=proof.pricing_snapshot_hash,
        )
        is None
    )


def test_function_term_counts_schemas_arguments_and_tool_results(tmp_path):
    registry = load(
        tmp_path,
        contract(
            billing_terms="local_function_tokens_only_including_failed_requests_v1",
            input_bound="openai_function_json_bytes_plus_attested_framing_v1",
            max_billable_input_tokens=1024,
        ),
    )
    proof = registry.get(registry.attestation_ids[0])
    assert proof.request_evidence.supports_local_function_tools
    validator = registry.get_validator(proof)
    tool = ModelToolDefinition("create_ticket", {"type": "object"})
    call = ModelToolCall("create_ticket", {"subject": "合成工单"}, "synthetic-id")
    history = (ModelMessage("assistant", tool_calls=(call,)),)
    result = ModelMessage("tool", "approved", tool_call_id="synthetic-id")
    assert validator.validate(
        ModelRequest(history + (result,), tools=(tool,)), max_billable_input_tokens=1024
    )
    for messages, definition in [
        (history + (ModelMessage("tool", "中" * 1000, tool_call_id="synthetic-id"),), tool),
        (history + (result,), ModelToolDefinition("create_ticket", {"description": "x" * 1000})),
        (
            (
                ModelMessage(
                    "assistant",
                    tool_calls=(
                        ModelToolCall("create_ticket", {"subject": "x" * 1000}, "synthetic-id"),
                    ),
                ),
                result,
            ),
            tool,
        ),
        (history + (result,), ModelToolDefinition("another_tool", {})),
    ]:
        assert not validator.validate(
            ModelRequest(messages, tools=(definition,)), max_billable_input_tokens=1024
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"tokens_per_utf8_byte": False},
        {"max_billable_input_tokens": -1},
        {"currency": "USD"},
        {"api_key": "secret-sentinel"},
        {"input_price_per_1m": 1.2},
        {"billing_terms": "successful_responses_only"},
        {"billing_terms": "local_function_tokens_only_including_failed_requests_v1"},
        {"input_bound": "openai_function_json_bytes_plus_attested_framing_v1"},
        {"valid_until": "2099-01-01"},
        {"base_url": "http://example.invalid/v1"},
    ],
)
def test_malformed_contract_has_safe_error(tmp_path, bad):
    with pytest.raises(CaseBudgetPricingError, match="deployment billing contracts") as error:
        load(tmp_path, contract(**bad))
    assert error.value.code == "CASE_BUDGET_CONFIG_INVALID"
    assert "secret-sentinel" not in str(error.value)


def test_repeated_json_keys_are_rejected(tmp_path):
    path = tmp_path / "billing.json"
    path.write_text('{"schema_version":1,"contracts":[],"contracts":[]}', encoding="utf-8")
    with pytest.raises(CaseBudgetPricingError):
        load_case_budget_registry(path)
