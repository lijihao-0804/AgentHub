"""Offline MEM-08 publication, dispatch, redelivery and aggregate counters."""

import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import MemoryConfigRequest, RuntimeConfigRequest
from apps.worker.tasks import memories as worker
from packages.agent_runtime import publish
from packages.agent_runtime.context_budget import ContextBudgetConfig, ContextBudgetPolicy
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService, _validate_runtime_config
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import CostEstimate, ModelResponse
from packages.observability import instrumentation
from packages.observability.telemetry import Telemetry
from tests.integration.test_memory_extraction_recovery import candidates as recovered_payload
from tests.unit.test_agent_publish import _agent
from tests.unit.test_context_policy_m2_runtime import _profile


async def snapshot(*, adaptive=False, profiled=True, alternate=True, window=32000):
    parent = _profile(total=128000)
    flash = replace(
        _profile(total=window, workspace=parent.workspace_id),
        model="flash",
        capabilities=replace(parent.capabilities, tool_calling=False, max_context_tokens=window),
    )
    memory = {"long_term_memory": True, "scope": "USER"}
    if alternate:
        memory["extractor_model_profile_id"] = str(flash.id).upper()
    cfg = {"memory": memory}
    if profiled:
        cfg["allocation_profile"] = "rag_v1"
    if adaptive:
        cfg["context_policy"] = {"policy_version": "adaptive_context_v1"}
    draft = RuntimeConfigRequest.model_validate(cfg).model_dump(exclude_none=True)
    agent = _agent(
        workspace_id=parent.workspace_id,
        model_profile_id=parent.id,
        runtime_config=_validate_runtime_config(draft),
    )
    service = AgentPublishService()
    service._resolve_model = AsyncMock(
        side_effect=[((p,), {p.id: "offline"}) for p in (parent, flash)]
    )
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    service._resolve_tools = AsyncMock(return_value=())
    raw, digest = await service._resolve_draft_spec(
        None, NS(workspace_id=str(agent.workspace_id)), agent
    )
    if alternate:
        assert service._resolve_model.await_args.kwargs == {
            "profile_id": flash.id,
            "extraction": True,
        }
    else:
        service._resolve_model.assert_awaited_once()
        assert raw == publish._resolved_spec(
            agent=agent, model=((parent,), {parent.id: "offline"}), bindings=(), tools=()
        )
    assert canonical_json_hash(raw) == digest
    return NS(
        resolved_spec=raw,
        resolved_spec_hash=digest,
        agent_id=agent.id,
        workspace_id=agent.workspace_id,
        spec_schema_version=raw["spec_schema_version"],
    )


@pytest.mark.parametrize("value", [None, True, "bad-id", {}, str(uuid4())])
def test_reject_invalid_or_disabled_extractor(value):
    memory = {
        "long_term_memory": not isinstance(value, str) or value == "bad-id",
        "extractor_model_profile_id": value,
    }
    with pytest.raises(ValidationError):
        MemoryConfigRequest.model_validate(memory)
    with pytest.raises(AgentHubError):
        _validate_runtime_config({"memory": memory})


@pytest.mark.asyncio
async def test_extractor_resolution_does_not_require_tools(monkeypatch):
    p = _profile()
    agent = _agent(runtime_config={"working_state_enabled": True})
    resolver = AsyncMock()
    resolver.resolve_chain.return_value = (
        replace(p, capabilities=replace(p.capabilities, tool_calling=False)),
    )
    monkeypatch.setattr(publish, "ModelProfileResolver", lambda repository: resolver)
    repo = AsyncMock()
    repo.get_provider_credential.return_value = NS(enabled=True, provider="offline", base_url=None)
    monkeypatch.setattr(publish, "SqlAlchemyModelGatewayRepository", lambda session: repo)
    await AgentPublishService()._resolve_model(None, None, agent, profile_id=p.id, extraction=True)
    assert resolver.resolve_chain.await_args.kwargs["required_capabilities"].required == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize("adaptive", [False, True])
@pytest.mark.parametrize("profiled", [False, True])
async def test_separate_frozen_extractor_and_budget(adaptive, profiled):
    version = await snapshot(adaptive=adaptive, profiled=profiled)
    raw = version.resolved_spec
    spec = parse_frozen_agent_spec(raw, workspace_id=version.workspace_id)
    ext = spec.memory_extractor
    assert ext.model_plan.primary.model == "flash"
    assert not ext.model_plan.primary.capabilities.tool_calling
    assert ext.model_plan.retry_policy.max_attempts == 1
    assert str(ext.model_plan.primary.id) == spec.runtime["memory"]["extractor_model_profile_id"]
    assert ext.runtime["context_budget"] != spec.runtime["context_budget"]
    assert ("context_policy" in ext.runtime) == adaptive
    assert ("allocation_profile" in ext.runtime) == profiled
    usage = ContextBudgetPolicy(ext, ContextBudgetConfig.from_runtime(ext.runtime)).admit().usage
    assert usage.available_input == (
        ext.runtime["context_policy"]["input_limit_tokens"] if adaptive else 29952
    )
    assert canonical_json_hash(raw) == version.resolved_spec_hash
    for path, value in [
        (("memory_extractor",), None),
        (("memory_extractor", "version"), "future"),
        (("memory_extractor", "model", "fallback_chain"), [str(uuid4())]),
        (("memory_extractor", "model", "profile_id"), str(uuid4())),
        (("memory_extractor", "model", "retry_policy"), {"max_attempts": 2}),
        (("memory_extractor", "context_budget", "reserved_output_tokens"), False),
        (("memory_extractor", "context_policy"), {}),
        (("runtime", "memory", "long_term_memory"), False),
    ]:
        broken = deepcopy(raw)
        node = broken
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        assert canonical_json_hash(broken) != version.resolved_spec_hash
        with pytest.raises(AgentHubError):
            parse_frozen_agent_spec(broken, workspace_id=version.workspace_id)
    del raw["runtime"]["memory"]["extractor_model_profile_id"]
    with pytest.raises(AgentHubError):
        parse_frozen_agent_spec(raw, workspace_id=version.workspace_id)


@pytest.fixture
def metrics(monkeypatch):
    telemetry = Telemetry(worker=True, metrics=True)
    monkeypatch.setattr(instrumentation, "_worker", telemetry)
    return telemetry


async def dispatch(
    monkeypatch,
    version,
    *,
    run_hash=None,
    quota=None,
    denied=False,
    replay=False,
    private_payload=None,
    uncertain=False,
    shared_payload=None,
):
    job = NS(status="RUNNING", claim_token=uuid4(), candidate_payload=[] if replay else None)
    if shared_payload is not None:
        job.candidate_payload = shared_payload
    if private_payload is not None:
        job.candidate_payload = private_payload
    run = NS(
        id=uuid4(),
        thread_id=uuid4(),
        input_text="private input"
        if shared_payload is None
        else "Team memory: Release day is Friday",
        created_by=uuid4(),
        agent_version_id=uuid4(),
        status="SUCCEEDED",
        resolved_spec_hash=run_hash,
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.side_effect = [run, version, job]
    session.execute.return_value = NS(rowcount=1)
    session.get.return_value = job
    monkeypatch.setattr(worker, "_claim_extraction", AsyncMock(return_value=job))
    context = NS(permissions={"agent_run", "agent_edit"})
    monkeypatch.setattr(
        worker,
        "_authorized_memory_context",
        AsyncMock(side_effect=[context, None if denied else context]),
    )
    store = AsyncMock()
    store.select.return_value = ()
    store.record.return_value = ()
    monkeypatch.setattr(worker, "SqlAlchemyMemoryStore", lambda factory: store)
    gateway = AsyncMock()
    calls = []

    async def generate(ctx, plan, request, *, before_provider_attempt):
        await before_provider_attempt()
        calls.append(plan.primary.model)
        if uncertain:
            raise TimeoutError
        return ModelResponse(
            content='{"memories":[]}',
            provider="offline",
            model=plan.primary.model,
            cost_estimate=CostEstimate(Decimal("0.125"), "USD"),
        )

    gateway.prepare_resolved.return_value = NS(generate_resolved=generate)

    # The legacy gateway double intentionally cannot accept workspace_quota.
    def old_gateway(session, credential_cipher, trace_sink):
        return gateway

    if quota is None:
        monkeypatch.setattr(worker, "SqlAlchemyModelGateway", old_gateway)
    else:
        constructor = Mock(return_value=gateway)
        monkeypatch.setattr(worker, "SqlAlchemyModelGateway", constructor)
        monkeypatch.setattr(
            worker, "worker_gateway_options", lambda settings: {"workspace_quota": quota}
        )
    await worker._extract_owned_memories(
        NS(environment="development", credential_master_key=None),
        lambda: session,
        workspace_id=version.workspace_id,
        run_id=run.id,
        request_id="offline",
    )
    if quota is not None:
        assert constructor.call_args.kwargs["workspace_quota"] is quota
    if shared_payload is not None or private_payload is not None:
        return store, gateway
    store.record.assert_not_awaited()
    return calls, gateway


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_field", [False, True])
async def test_shared_orphan_recovery_uses_only_admitted_wire_fields(
    monkeypatch, metrics, extra_field
):
    version = await snapshot()
    del version.resolved_spec["runtime"]["memory"]["scope"]
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    payload = recovered_payload()
    assert payload == [{"content": "Release day is Friday", "kind": "PREFERENCE"}]
    if extra_field:
        payload[0]["supersedes_id"] = None
    store, gateway = await dispatch(monkeypatch, version, shared_payload=payload)
    gateway.prepare_resolved.assert_not_awaited()
    if extra_field:
        store.record.assert_not_awaited()
    else:
        store.record.assert_awaited_once()
        (candidate,) = store.record.await_args.kwargs["candidates"]
        assert candidate.content == "Release day is Friday"
        assert candidate.evidence is None and candidate.supersedes_id is None
        assert b'agenthub_memory_extractions_total{outcome="completed"} 1.0' in metrics.scrape()
    assert b"agenthub_memory_extraction_pricing_total{" not in metrics.scrape()


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate", [False, True])
async def test_worker_dispatch_price_and_old_constructor(monkeypatch, metrics, alternate):
    version = await snapshot(adaptive=True, alternate=alternate)
    if not alternate:
        assert "memory_extractor" not in version.resolved_spec
        del version.resolved_spec_hash
    calls, _ = await dispatch(monkeypatch, version, quota=object() if alternate else None)
    assert calls == ["flash" if alternate else "offline-deployment"]
    text = metrics.scrape().decode()
    assert 'agenthub_memory_extractions_total{outcome="empty"} 1.0' in text
    assert 'agenthub_memory_extraction_cost_total{currency="USD",pricing="estimated"} 0.125' in text
    assert 'agenthub_memory_extraction_pricing_total{pricing="estimated"} 1.0' in text
    assert "private input" not in text and "flash" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["hash", "run_hash", "missing", "denied", "replay", "budget", "unknown"]
)
async def test_worker_fences(monkeypatch, metrics, case):
    version = await snapshot(window=2100 if case == "budget" else 32000)
    if case == "hash":
        version.resolved_spec["memory_extractor"]["model"]["model"] = "substituted"
    if case == "missing":
        del version.resolved_spec_hash
    calls, gateway = await dispatch(
        monkeypatch,
        version,
        run_hash="x" * 64 if case == "run_hash" else None,
        denied=case == "denied",
        replay=case == "replay",
        uncertain=case == "unknown",
    )
    if case != "unknown":
        gateway.prepare_resolved.assert_not_awaited()
        assert not calls
    else:
        assert calls == ["flash"]
    outcome = {"replay": "empty", "denied": "skipped", "unknown": "unknown"}.get(case, "failed")
    text = metrics.scrape().decode()
    assert f'agenthub_memory_extractions_total{{outcome="{outcome}"}} 1.0' in text
    assert "agenthub_memory_extraction_cost_total{" not in text


def test_metrics_are_bounded_and_fail_open(metrics, monkeypatch):
    for cost in [
        None,
        CostEstimate(Decimal(2), "CNY", False),
        CostEstimate(Decimal(3), "XXX"),
        NS(amount=Decimal("Infinity"), currency="USD", is_estimate=True),
    ]:
        instrumentation.memory_extraction_price(NS(cost_estimate=cost))
    instrumentation.memory_extraction_outcome("SECRET")
    text = metrics.scrape().decode()
    assert "SECRET" not in text and "XXX" not in text
    for name in ("missing", "reported", "unsupported", "invalid"):
        assert f'agenthub_memory_extraction_pricing_total{{pricing="{name}"}} 1.0' in text
    assert 'agenthub_memory_extraction_cost_total{currency="CNY",pricing="reported"} 2.0' in text
    monkeypatch.setattr(metrics, "memory_price", Mock(side_effect=RuntimeError))
    instrumentation.memory_extraction_price(NS())


def test_multiprocess(tmp_path):
    env = dict(os.environ, PROMETHEUS_MULTIPROC_DIR=str(tmp_path))
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from decimal import Decimal
from types import SimpleNamespace
from prometheus_client import Counter
from packages.observability.telemetry import Telemetry
t=Telemetry(worker=True,metrics=True)
t.memory_outcome("completed")
t.memory_price(SimpleNamespace(amount=Decimal("0.1"),currency="USD",is_estimate=True))
Counter("secret_unrelated","unsafe").inc()
""",
        ],
        env=env,
        check=True,
    )
    scrape = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from packages.observability.telemetry import Telemetry\n"
            "print(Telemetry(metrics=True).scrape().decode())",
        ],
        env=env,
    )
    assert b"secret_unrelated" not in scrape
    for name in ("extractions", "extraction_cost", "extraction_pricing"):
        assert f"agenthub_memory_{name}_total".encode() in scrape


@pytest.mark.asyncio
async def test_removed_extractor_cannot_redirect_cost_to_main(monkeypatch, metrics):
    version = await snapshot()
    del version.resolved_spec["memory_extractor"]
    del version.resolved_spec["runtime"]["memory"]["extractor_model_profile_id"]
    calls, gateway = await dispatch(monkeypatch, version)
    assert not calls
    gateway.prepare_resolved.assert_not_awaited()
    assert b'agenthub_memory_extractions_total{outcome="failed"} 1.0' in metrics.scrape()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["private input", "other actor", " ", None])
async def test_private_replay_checks_evidence_without_charging(monkeypatch, metrics, evidence):
    version = await snapshot()
    payload = [{"content": "Prefer window seats", "kind": "PREFERENCE", "evidence": evidence}]
    store, gateway = await dispatch(monkeypatch, version, private_payload=payload)
    gateway.prepare_resolved.assert_not_awaited()
    assert b"agenthub_memory_extraction_pricing_total{" not in metrics.scrape()
    if evidence == "private input":
        store.record.assert_awaited_once()
        assert store.record.await_args.kwargs["owner_user_id"] is not None
    else:
        store.record.assert_not_awaited()
        assert b'agenthub_memory_extractions_total{outcome="failed"} 1.0' in metrics.scrape()
