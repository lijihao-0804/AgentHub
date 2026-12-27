"""Offline checks for live profiles and immutable execution bindings."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.product_control_plane import (
    ModelProfileCreateRequest,
    ModelProfilePatchRequest,
)
from packages.agent_runtime.frozen import parse_frozen_agent_spec, verified_agent_spec
from packages.agent_runtime.summary_service import SummaryServiceError
from packages.agent_runtime.summary_worker import SummaryWorker
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import (
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.profile_resolution import ModelProfileResolver
from tests.unit.test_gateway_profile_g7 import ADMIN, PROFILE, _session
from tests.unit.test_model_gateway_service import FakeAdapter, FakeRepository, request, setup_chain
from tests.unit.test_provider_egress_binding import _legacy_spec
from tests.unit.test_summary_worker_m4 import setup_worker as setup_worker


@pytest.mark.parametrize("seconds", ["0.001", 30, "300.001", 600])
def test_create_patch_and_omission(seconds):
    create = ModelProfileCreateRequest(**{**PROFILE, "timeout_seconds": seconds})
    patch = ModelProfilePatchRequest(timeout_seconds=seconds)
    assert create.timeout_seconds == patch.timeout_seconds == Decimal(str(seconds))
    assert ModelProfilePatchRequest(enabled=False).model_dump(exclude_unset=True) == {
        "enabled": False
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seconds", [None, True, -1, 0, "0.0001", "600.001", "99999.999", "NaN", "Infinity"]
)
async def test_wire_and_service_reject_before_mutation_or_commit(seconds):
    with pytest.raises(ValidationError):
        ModelProfileCreateRequest(**{**PROFILE, "timeout_seconds": seconds})
    with pytest.raises(ValidationError):
        ModelProfilePatchRequest(timeout_seconds=seconds)
    values = ModelProfileCreateRequest(**PROFILE).model_dump()
    service, session = ProductControlPlaneService(), _session()
    profile = SimpleNamespace(id=uuid4(), **values)
    session.scalar.return_value = profile
    with pytest.raises(AgentHubError) as create:
        await service.create_model_profile(session, ADMIN, {**values, "timeout_seconds": seconds})
    with pytest.raises(AgentHubError) as patch:
        await service.patch_model_profile(
            session, ADMIN, profile.id, {"enabled": False, "timeout_seconds": seconds}
        )
    assert create.value.code == patch.value.code == "INVALID_MODEL_PROFILE"
    assert profile.timeout_seconds == 30 and profile.enabled
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_out_of_range_legacy_profile_can_be_corrected():
    service, session = ProductControlPlaneService(), _session()
    values = ModelProfileCreateRequest(**PROFILE).model_dump()
    profile = SimpleNamespace(id=uuid4(), **{**values, "timeout_seconds": Decimal("99999.999")})
    session.scalar.return_value = profile
    result = await service.patch_model_profile(
        session, ADMIN, profile.id, {"timeout_seconds": Decimal("300.001")}
    )
    assert result.timeout_seconds == Decimal("300.001")
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("schema", range(1, 6))
def test_legacy_snapshot_timeouts_preserve_input_and_hash(schema):
    agent, raw = _legacy_spec(schema)
    raw["model"]["timeout_seconds"] = "300.001"
    before = deepcopy(raw)
    version = SimpleNamespace(
        resolved_spec=raw,
        spec_schema_version=schema,
        workspace_id=agent.workspace_id,
        resolved_spec_hash=canonical_json_hash(raw),
    )
    assert verified_agent_spec(version).model_plan.primary.timeout_seconds == Decimal("300.001")
    assert raw == before and canonical_json_hash(raw) == version.resolved_spec_hash


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("seconds", ["600.001", "NaN", "Infinity", "0.0001", True])
def test_frozen_bounds_reject_without_clamping(fallback, seconds):
    agent, raw = _legacy_spec(2)
    model = raw["model"]
    if fallback:
        other = {**model, "profile_id": str(uuid4())}
        model["fallback_profiles"] = [other]
        model["fallback_chain"] = [other["profile_id"]]
        model = other
    model["timeout_seconds"] = seconds
    with pytest.raises(AgentHubError) as exc:
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert exc.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"
    assert model["timeout_seconds"] == seconds


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [0, 1])
async def test_live_and_direct_frozen_plans_rejected_before_dispatch(position):
    context, rows, credential = setup_chain()
    repository = FakeRepository(rows, [credential])
    resolver = ModelProfileResolver(repository)
    rows[position].timeout_seconds = Decimal("600")
    chain = await resolver.resolve_chain(context, rows[0].id)
    frozen = [
        ResolvedModelExecutionProfile(
            id=p.id,
            workspace_id=p.workspace_id,
            provider_credential_id=p.provider_credential_id,
            model=p.model,
            provider=credential.provider,
            temperature=p.temperature,
            max_tokens=p.max_tokens,
            timeout_seconds=p.timeout_seconds,
            capabilities=p.capabilities,
        )
        for p in chain
    ]
    rows[position].timeout_seconds = Decimal("600.001")
    with pytest.raises(ModelGatewayError) as live:
        await resolver.resolve_chain(context, rows[0].id)
    assert live.value.code == ModelGatewayErrorCode.MODEL_BAD_RESPONSE
    frozen[position] = replace(frozen[position], timeout_seconds=Decimal("600.001"))
    plan = ResolvedModelExecutionPlan(frozen[0], (frozen[1],))
    adapter = FakeAdapter()
    gateway = ModelGatewayService(repository, adapter)
    for operation in ("generate", "stream"):
        with pytest.raises(ModelGatewayError) as invalid:
            await gateway.prepare_resolved(context, plan, request(), operation=operation)
        assert invalid.value.code == ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID
    assert not adapter.stream_calls and not adapter.complete_calls


@pytest.mark.asyncio
async def test_summary_stops_before_lease_or_dispatch_on_long_timeout(setup_worker):
    claim, context, spec, service, gateway, events = setup_worker
    primary = replace(spec.model_plan.primary, timeout_seconds=Decimal("600.001"))
    spec = replace(spec, model_plan=replace(spec.model_plan, primary=primary))
    with pytest.raises(SummaryServiceError) as exc:
        await SummaryWorker(service, gateway).run_claimed(
            claimed=claim, context=context, frozen_spec=spec, pricing_snapshot_id=uuid4()
        )
    assert exc.value.code == "SUMMARY_WORKER_POLICY_INVALID"
    assert not events and not gateway.calls
