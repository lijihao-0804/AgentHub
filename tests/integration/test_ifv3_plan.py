"""Migrated, loopback-only PostgreSQL test of the offline V3 registration boundary."""

import asyncio
import os
import socket
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.models import Organization, OrganizationMembership, User, Workspace
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation import external
from packages.evaluation.datasets import EvaluationDatasetService
from packages.evaluation.history.holdout import EvaluationHoldoutBudget
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    PricingSnapshot,
)
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.models import ModelProfile, ProviderCredential
from scripts.interviewforge_v3_plan import FreezeRequest, case_key, freeze_plan

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(scope="module")
def migrated_database():
    target = os.environ.get("AGENTHUB_TEST_DATABASE_URL")
    if not target:
        pytest.skip("Requires an isolated loopback test PostgreSQL database.")
    url = make_url(target)
    if url.host != "127.0.0.1" or url.get_backend_name() != "postgresql" or url.query:
        pytest.skip("Only a direct loopback test database is supported.")
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(Settings.model_config, "env_file", None)
        patch.setenv("AGENTHUB_DATABASE_URL", target)
        patch.setenv("AGENTHUB_CREDENTIAL_MASTER_KEY", uuid4().hex)
        patch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
        get_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
            yield url.set(drivername="postgresql+asyncpg")
        finally:
            get_settings.cache_clear()


@pytest_asyncio.fixture
async def factory(migrated_database):
    # Windows creates a private socketpair when initializing the selector loop.
    # Install the guard inside that loop, before publication or registration.
    allowed = (migrated_database.host, migrated_database.port or 5432)
    original_connect = socket.socket.connect
    original_lookup = socket.getaddrinfo

    def connect(sock, address):
        if address != allowed:
            raise AssertionError("Unexpected outbound connection.")
        return original_connect(sock, address)

    def lookup(host, port, *args, **kwargs):
        if host != allowed[0]:
            raise AssertionError("Unexpected name lookup.")
        return original_lookup(host, port, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", connect)
        patch.setattr(socket, "getaddrinfo", lookup)
        engine, sessions = create_database(migrated_database)
        try:
            yield sessions
        finally:
            await engine.dispose()


async def _publish(factory, channel="COACH"):
    async with factory() as db:

        async def add(row):
            db.add(row)
            await db.flush()
            return row.id

        email = f"{uuid4().hex}@example.invalid"
        actor = await add(User(email=email, normalized_email=email, password_hash="disabled"))
        org = await add(Organization(name="isolated", created_by=actor))
        db.add(OrganizationMembership(organization_id=org, user_id=actor, role="OWNER"))
        workspace = await add(Workspace(name="ifv3", organization_id=org))
        context = (
            await TenantService().get_workspace_access(
                db,
                principal=PrincipalContext(
                    user_id=str(actor), request_id=str(uuid4()), trace_id=str(uuid4())
                ),
                workspace_id=workspace,
            )
        ).context
        provider = "openai-compatible"
        model = "local-synthetic"
        cred = await add(
            ProviderCredential(
                workspace_id=workspace,
                name="lab",
                provider=provider,
                base_url="https://synthetic.invalid/v1",
                secret_ciphertext=ProviderCredentialCipher.from_settings().encrypt(uuid4().hex),
                secret_version=1,
            )
        )
        profile = await add(
            ModelProfile(
                workspace_id=workspace,
                provider_credential_id=cred,
                model=model,
                temperature=0.1,
                max_tokens=8192,
                timeout_seconds=90,
                capabilities={
                    "tool_calling": True,
                    "streaming": True,
                    "gateway_adapter": "native",
                    "max_context_tokens": 32768,
                    "max_output_tokens": 8192,
                    "stream_usage": True,
                },
            )
        )
        publisher = AgentPublishService(settings=get_settings())
        draft = await publisher.create_draft(
            db,
            context,
            name="isolated",
            system_prompt="Synthetic only.",
            model_profile_id=profile,
            runtime_config={"memory": {"long_term_memory": False}},
        )
        version = await publisher.publish(db, context, draft.id)
        price = await EvaluationDatasetService().create_pricing_snapshot(
            db,
            context=context,
            name="synthetic",
            provider=provider,
            model=model,
            currency="CNY",
            input_price_per_1m="1",
            output_price_per_1m="2",
            cached_input_price_per_1m="0.5",
            effective_at=datetime(2026, 1, 1, tzinfo=UTC),
            source_note="Synthetic only.",
        )
        return context, FreezeRequest(
            actor_id=actor,
            workspace_id=workspace,
            request_id=uuid4(),
            agent_version_id=version.id,
            resolved_spec_hash=version.resolved_spec_hash,
            pricing_snapshot_id=price.id,
            pricing_snapshot_hash=price.content_hash,
            channel=channel,
            case_count=2,
            server_build="d" * 40,
            client_build="b" * 40,
            paper_hash="1" * 64,
            rubric_hash="2" * 64,
            method_hash="3" * 64,
            max_cost_cny="0.5",
            ttl_seconds=1800,
        )


async def _freeze(factory, ctx, req):
    async with factory() as session:
        return await freeze_plan(session, context=ctx, request=req)


async def _verify(factory, req, manifest):
    async with factory() as session:

        async def only(model):
            return (
                await session.scalars(select(model).where(model.workspace_id == req.workspace_id))
            ).one()

        version = await only(AgentVersion)
        assert version.resolved_spec["model"]["provider"] == "openai-compatible"
        assert version.resolved_spec["model"]["capabilities"]["gateway_adapter"] == "native"
        assert canonical_json_hash(version.resolved_spec) == req.resolved_spec_hash
        assert (
            pricing_snapshot_content_hash(await only(PricingSnapshot)) == req.pricing_snapshot_hash
        )
        dataset = await only(EvaluationDatasetVersion)
        assert dataset.status == "PUBLISHED"
        assert str(dataset.id) == manifest["dataset_version_id"]
        exp = await only(EvaluationExperiment)
        assert exp.status == "READY" and exp.purpose == "HOLDOUT_VALIDATION"
        assert exp.spec_json["runtime"]["execution_policy"]["mode"] == "READ_ONLY"
        assert exp.spec_json["runtime"]["budget_policy"] == req.budget()
        assert exp.spec_json["variants"][0]["variant_metadata"]["interviewforge-v3"] == (
            req.model_dump(mode="json")
        )
        run = await only(EvaluationExperimentRun)
        assert run.status == "RUNNING" and str(run.id) == manifest["run_id"]
        assert run.lease_expires_at == datetime.fromisoformat(manifest["expires_at"])
        assert external.validate_plan(run)["plan_hash"] == manifest["plan_hash"]
        budget = await only(EvaluationHoldoutBudget)
        assert budget.used_exposures == budget.max_exposures == 1
        exposure = await only(EvaluationExperimentHoldoutExposure)
        assert exposure.experiment_run_id == run.id and exposure.exposure_index == 1
        items = (
            await session.scalars(
                select(EvaluationDatasetItem)
                .where(EvaluationDatasetItem.workspace_id == req.workspace_id)
                .order_by(EvaluationDatasetItem.ordinal)
            )
        ).all()
        assert len(items) == req.case_count
        for i, item in enumerate(items):
            assert item.input == {"question": case_key(req, i)}
            assert item.case_key == manifest["trials"][i]["case_key"]
            assert item.expected == {"answer": "sha256:" + req.paper_hash, "citations": []}
        assert (
            await session.scalar(
                select(AgentRun.id).where(AgentRun.workspace_id == req.workspace_id)
            )
            is None
        )


@pytest.mark.parametrize("channel", ["COACH", "VOICE", "INTERACTIVE_UI"])
async def test_native_freeze_recover_and_deliver(factory, channel):
    ctx, req = await _publish(factory, channel)
    first, second = await asyncio.gather(_freeze(factory, ctx, req), _freeze(factory, ctx, req))
    assert first == second
    await _verify(factory, req, first)
    for update in ({"rubric_hash": "f" * 64}, {"request_id": uuid4()}):
        with pytest.raises(AgentHubError) as error:
            await _freeze(factory, ctx, req.model_copy(update=update))
        assert error.value.status_code == 409
    payload = external.Delivery(
        plan_hash=first["plan_hash"],
        method_hash=req.method_hash,
        client_build=req.client_build,
        receipts=[
            external.Receipt(
                case_execution_key=trial["case_execution_key"],
                agent_version_id=req.agent_version_id,
                resolved_spec_hash=req.resolved_spec_hash,
                evidence_hash=f"{i + 10:064x}",
                status="FINAL",
                checks=dict.fromkeys(first["required_checks"], "PASS"),
                cost_cny="0",
                latency_ms=10,
            )
            for i, trial in enumerate(first["trials"])
        ],
    )
    async with factory() as db:
        delivered = await external.deliver(db, ctx, UUID(first["run_id"]), payload)
        assert delivered["accepted"] == req.case_count and delivered["status"] == "SUCCEEDED"
    restored = await _freeze(factory, ctx, req)
    assert restored == {**first, "status": "SUCCEEDED"}


async def test_different_request_race(factory):
    ctx, req = await _publish(factory)
    other = req.model_copy(update={"request_id": uuid4(), "channel": "VOICE", "case_count": 1})
    results = await asyncio.gather(
        _freeze(factory, ctx, req), _freeze(factory, ctx, other), return_exceptions=True
    )
    assert sum(isinstance(r, AgentHubError) and r.status_code == 409 for r in results) == 1
    (winner,) = [r for r in results if isinstance(r, dict)]
    chosen = req if winner["request_id"] == str(req.request_id) else other
    await _verify(factory, chosen, winner)


async def test_isolation_and_failed_commit_window(factory, monkeypatch):
    ctx, req = await _publish(factory)
    _, peer = await _publish(factory)
    for update in (
        {"agent_version_id": peer.agent_version_id},
        {"pricing_snapshot_id": peer.pricing_snapshot_id},
        {"workspace_id": peer.workspace_id},
        {"actor_id": peer.actor_id},
        {"pricing_snapshot_hash": "f" * 64},
        {"resolved_spec_hash": "f" * 64},
    ):
        with pytest.raises(AgentHubError) as error:
            await _freeze(factory, ctx, req.model_copy(update=update))
        assert error.value.status_code in (403, 404, 409)
    register = external.register

    async def interrupt(*args):
        assert (await register(*args))["exposure_index"] == 1
        raise RuntimeError("after registration")

    with monkeypatch.context() as patch:
        patch.setattr(external, "register", interrupt)
        with pytest.raises(RuntimeError, match="after registration"):
            await _freeze(factory, ctx, req)
    async with factory() as db:
        for model in (
            EvaluationDataset,
            EvaluationDatasetVersion,
            EvaluationDatasetItem,
            EvaluationExperiment,
            EvaluationExperimentVariant,
            EvaluationExperimentRun,
            EvaluationExperimentCaseResult,
            EvaluationHoldoutBudget,
            EvaluationExperimentHoldoutExposure,
        ):
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.workspace_id.in_([req.workspace_id, peer.workspace_id]))
                )
                == 0
            )
    await _verify(factory, req, await _freeze(factory, ctx, req))
