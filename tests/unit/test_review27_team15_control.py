"""Offline control-plane writes, rollback and health dispatch with real ORM rows."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, event, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentTool,
    AgentWikiBinding,
    Tool,
    ToolRevision,
)
from packages.control_plane.models import AuditLog
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.control_plane.rbac import WORKSPACE_ADMIN_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.contracts import ModelResponse
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.pilot_budget_models import SupportPilotBudget

pytestmark = pytest.mark.asyncio


class _LocalSession:
    def __init__(self, sync):
        self.sync = sync
        self.add = sync.add
        self.add_all = sync.add_all
        self.expunge = sync.expunge

    def __contains__(self, row):
        return row in self.sync

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            return getattr(self.sync, name)(*args, **kwargs)

        return call


@pytest.fixture
def db(monkeypatch):
    cipher = ProviderCredentialCipher(Fernet.generate_key())
    monkeypatch.setattr(ProviderCredentialCipher, "from_settings", lambda: cipher)
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.2
    )
    # Copy just the column layout into SQLite. PostgreSQL locking, constraints
    # and RLS are intentionally not simulated by this fixture.
    schema = MetaData()
    for model in (
        AuditLog,
        ProviderCredential,
        ModelProfile,
        Tool,
        ToolRevision,
        Agent,
        AgentKnowledgeBinding,
        AgentWikiBinding,
        AgentTool,
        SupportPilotBudget,
    ):
        Table(
            model.__tablename__,
            schema,
            *(
                Column(
                    column.name,
                    JSON() if isinstance(column.type, (ARRAY, JSONB)) else column.type,
                    primary_key=column.primary_key,
                )
                for column in model.__table__.columns
            ),
        )
    schema.create_all(engine)
    keys = []
    statements = []
    workspace_id, agent_id = uuid4(), uuid4()
    with engine.begin() as conn:
        conn.execute(
            schema.tables["agents"].insert().values(id=agent_id, workspace_id=workspace_id)
        )
        raw = conn.connection.driver_connection
        raw.create_function("current_setting", 1, lambda name: "read committed")
        raw.create_function("hashtextextended", 2, lambda key, seed: key)
        raw.create_function("pg_advisory_xact_lock", 1, keys.append)

    @event.listens_for(engine, "before_cursor_execute")
    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    context = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(user_id=str(uuid4()), request_id="team15", trace_id="test"),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
        workspace_id=str(workspace_id),
        permissions=WORKSPACE_ADMIN_PERMISSIONS | {"workspace_read"},
    )
    with Session(engine, expire_on_commit=False) as sync:
        yield SimpleNamespace(
            session=_LocalSession(sync),
            sync=sync,
            ctx=context,
            agent_id=agent_id,
            cipher=cipher,
            engine=engine,
            service=ProductControlPlaneService(),
            statements=statements,
            keys=keys,
        )
    engine.dispose()


async def _credential(db):
    item = await db.service.create_provider_credential(
        db.session,
        db.ctx,
        provider="deepseek",
        name="example-name",
        secret="synthetic-initial",
        base_url="https://api.deepseek.com",
        enabled=True,
    )
    return item["id"]


async def _profile(db, credential_id, *, enabled=True, capabilities=None):
    return await db.service.create_model_profile(
        db.session,
        db.ctx,
        {
            "provider_credential_id": credential_id,
            "model": "deepseek-flash",
            "temperature": 0,
            "max_tokens": 256,
            "timeout_seconds": 5,
            "capabilities": capabilities or {},
            "enabled": enabled,
        },
    )


async def test_writes_have_scoped_audits_and_never_attach_new_plaintext(db):
    @event.listens_for(db.sync, "after_attach")
    def check_attached(session, row):
        if isinstance(row, ProviderCredential):
            assert row.secret is None and row.secret_ciphertext

    @event.listens_for(db.sync, "before_flush")
    def check_rotation(session, flush_context, instances):
        for row in session.dirty:
            if isinstance(row, ProviderCredential):
                assert row.secret is None

    session, ctx, svc = db.session, db.ctx, db.service
    cid = await _credential(db)
    await svc.patch_provider_credential(session, ctx, cid, {"name": "updated"})
    await svc.rotate_provider_secret(session, ctx, cid, "synthetic-new")
    credential = db.sync.get(ProviderCredential, cid)
    assert credential.secret is None
    assert db.cipher.decrypt(credential.secret_ciphertext) == "synthetic-new"
    profile = await _profile(db, cid)
    await svc.patch_model_profile(session, ctx, profile.id, {"max_tokens": 128})
    tool = await svc.create_tool(session, ctx, "calculator")
    await svc.patch_tool(session, ctx, tool["id"], {"description": "example-description"})
    await svc.replace_knowledge_bindings(session, ctx, db.agent_id, [])
    await svc.replace_wiki_binding(session, ctx, db.agent_id, None)
    await svc.replace_tool_bindings(
        session, ctx, db.agent_id, [{"tool_id": tool["id"], "tool_revision_id": None}]
    )
    await svc.replace_tool_bindings(session, ctx, db.agent_id, [])
    db.sync.rollback()
    logs = list(db.sync.scalars(select(AuditLog)))
    assert sorted(row.action for row in logs) == sorted(
        [
            "provider_credential.create",
            "provider_credential.update",
            "provider_credential.rotate",
            "model_profile.create",
            "model_profile.update",
            "tool.create",
            "tool.update",
            "agent.knowledge_bindings.replace",
            "agent.wiki_binding.replace",
            "agent.tool_bindings.replace",
            "agent.tool_bindings.replace",
        ]
    )
    assert sorted(row.safe_metadata["binding_count"] for row in logs if row.safe_metadata) == [
        0,
        0,
        0,
        1,
    ]
    for row in logs:
        assert row.workspace_id == UUID(ctx.workspace_id)
        assert row.actor_user_id == UUID(ctx.user_id)
        assert row.organization_id == UUID(ctx.organization.organization_id)
        assert row.request_id == "team15"
        assert row.resource_id in {str(cid), str(profile.id), str(tool["id"]), str(db.agent_id)}
        assert set(row.safe_metadata) <= {"binding_count"}


async def test_failed_audit_rolls_back_the_business_change(db):
    cid = await _credential(db)
    db.sync.connection().exec_driver_sql("""
        CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs
        BEGIN SELECT RAISE(ABORT, 'synthetic audit store unavailable'); END
    """)
    with pytest.raises(AgentHubError) as exc:
        await db.service.patch_provider_credential(db.session, db.ctx, cid, {"enabled": False})
    assert exc.value.code == "PROVIDER_CREDENTIAL_UPDATE_FAILED"
    assert db.sync.get(ProviderCredential, cid).enabled
    assert list(db.sync.scalars(select(AuditLog.action))) == ["provider_credential.create"]


async def test_fallback_graph_and_route_patch_share_guard_before_read(db):
    cid = await _credential(db)
    db.statements.clear()
    a = await _profile(db, cid)
    assert "pg_advisory_xact_lock" in db.statements[0]
    b = await _profile(db, cid)
    db.statements.clear()
    await db.service.patch_model_profile(db.session, db.ctx, a.id, {"fallback_profile_id": b.id})
    assert "pg_advisory_xact_lock" in db.statements[0]
    with pytest.raises(AgentHubError) as exc:
        await db.service.patch_model_profile(
            db.session, db.ctx, b.id, {"fallback_profile_id": a.id}
        )
    assert exc.value.code == "MODEL_PROFILE_FALLBACK_CYCLE"
    assert b.fallback_profile_id is None
    db.sync.rollback()
    db.statements.clear()
    await db.service.patch_provider_credential(db.session, db.ctx, cid, {"base_url": None})
    assert "pg_advisory_xact_lock" in db.statements[0]
    assert db.keys == [f"agenthub:model-profile:{db.ctx.workspace_id}"] * 5


async def test_profile_writer_rejects_a_stale_transaction_snapshot(db):
    cid = await _credential(db)
    raw = db.sync.connection().connection.driver_connection
    raw.create_function("current_setting", 1, lambda name: "repeatable read")
    with pytest.raises(AgentHubError) as exc:
        await _profile(db, cid)
    assert exc.value.code == "MODEL_PROFILE_WRITE_CONFLICT"
    assert not db.sync.new


async def test_route_update_rechecks_disabled_profiles_before_mutation(db):
    cid = await _credential(db)
    await _profile(db, cid)
    await _profile(
        db,
        cid,
        enabled=False,
        capabilities={"reasoning_mode": "low", "reasoning_modes": ["low", "high"]},
    )
    row = db.sync.get(ProviderCredential, cid)
    with pytest.raises(AgentHubError) as exc:
        await db.service.patch_provider_credential(
            db.session, db.ctx, cid, {"name": "changed", "base_url": "https://proxy.invalid/v1"}
        )
    assert exc.value.code == "INVALID_MODEL_PROFILE"
    assert row.name == "example-name" and row.base_url == "https://api.deepseek.com"
    assert not db.sync.dirty
    assert "provider_credential.update" not in db.sync.scalars(select(AuditLog.action))


@pytest.mark.parametrize("quota_enabled", [False, True])
async def test_health_returns_connection_before_quota_and_adapter(db, quota_enabled):
    profile = await _profile(db, await _credential(db))
    profile_id = profile.id
    calls = []

    def check_released(stage):
        assert not db.sync.in_transaction()
        assert db.engine.pool.checkedout() == 0
        calls.append(stage)

    class Quota:
        @asynccontextmanager
        async def reserve(self, *args, **kwargs):
            check_released("quota")
            yield None

    class Adapter:
        async def health(self, resolved, credential):
            check_released("health")
            assert credential.secret == "synthetic-initial"

        async def complete(self, resolved, credential, request):
            check_released("complete")
            assert credential.secret == "synthetic-initial"
            assert request.messages[0].content == "ping"
            return ModelResponse("pong", credential.provider, resolved.model)

    gateway = SqlAlchemyModelGateway(
        db.session,
        adapter=Adapter(),
        credential_cipher=db.cipher,
        workspace_quota=Quota() if quota_enabled else None,
    )
    repository = gateway.repository
    result = await db.service.test_model_profile(db.session, db.ctx, profile_id, gateway)
    assert result["status"] == "healthy"
    assert gateway.repository is repository
    assert calls == (["quota", "complete"] if quota_enabled else ["health"])
    assert "model_profile.test_requested" in db.sync.scalars(select(AuditLog.action))
