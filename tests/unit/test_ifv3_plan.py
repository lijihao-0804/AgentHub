"""Credential-free operator tests. SQLite adapts SQL dialect only, never a live tenant."""

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import (
    ARRAY,
    JSON,
    Column,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from packages.agent_runtime.models import AgentVersion
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation import external
from packages.evaluation.build_identity import EnvironmentBuildIdentityProvider
from packages.evaluation.datasets import validate_dataset_items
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
from packages.evaluation.policy.models import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
)
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from scripts import interviewforge_v3_plan as plan


def _request(**overrides):
    fields = dict(
        request_id=uuid4(),
        workspace_id=uuid4(),
        actor_id=uuid4(),
        agent_version_id=uuid4(),
        pricing_snapshot_id=uuid4(),
        paper_hash="a" * 64,
        rubric_hash="b" * 64,
        case_count=3,
        method_hash="c" * 64,
        server_build="d" * 40,
        client_build="e" * 40,
        channel="COACH",
        max_cost_cny="0.015",
        ttl_seconds=900,
    )
    return plan.FreezeRequest(**(fields | overrides))


def _schema(engine):
    # Reuse ORM columns without the PostgreSQL casts or unrelated FK dependencies.
    metadata = MetaData()
    for model in (
        User,
        Workspace,
        OrganizationMembership,
        WorkspaceMembership,
        AgentVersion,
        PricingSnapshot,
        EvaluationDataset,
        EvaluationDatasetVersion,
        EvaluationDatasetItem,
        EvaluationExperiment,
        EvaluationExperimentVariant,
        EvaluationExperimentRun,
        EvaluationExperimentCaseResult,
        EvaluationHoldoutBudget,
        EvaluationExperimentHoldoutExposure,
        EvaluationExecutionPolicy,
        EvaluationExecutionPolicyVersion,
        SupportPilotBudget,
    ):
        original = model.__table__
        Table(
            original.name,
            metadata,
            *(
                Column(
                    c.name,
                    JSON if isinstance(c.type, (JSONB, ARRAY)) else c.type,
                    primary_key=c.primary_key,
                )
                for c in original.c
            ),
            *(
                UniqueConstraint(*constraint.columns.keys())
                for constraint in original.constraints
                if isinstance(constraint, UniqueConstraint)
            ),
        )
    metadata.create_all(engine)


def _seed(db, req):
    org = uuid4()
    ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            organization_id=str(org),
            org_role="MEMBER",
            principal=PrincipalContext(
                user_id=str(req.actor_id), request_id="unit", trace_id="unit"
            ),
        ),
        workspace_id=str(req.workspace_id),
        workspace_role="DEVELOPER",
        permissions={"workspace_read", "evaluation_manage", "evaluation_run"},
    )
    spec = {
        "spec_schema_version": 2,
        "model": {
            "profile_id": str(uuid4()),
            "credential_ref": str(uuid4()),
            "provider": "synthetic",
            "model": "fixture",
            "temperature": 0,
            "max_tokens": 10,
            "timeout_seconds": 2,
            "capabilities": {},
        },
        "prompt": {"system": "synthetic"},
        "retrieval": {"knowledge_bindings": []},
    }
    price = PricingSnapshot(
        workspace_id=req.workspace_id,
        id=req.pricing_snapshot_id,
        name="fixture",
        provider="synthetic",
        model="fixture",
        currency="CNY",
        input_price_per_1m=Decimal("1.00000000"),
        output_price_per_1m=Decimal("2.00000000"),
        effective_at=datetime(2025, 1, 1),
        source_note="synthetic",
        created_by=req.actor_id,
    )
    price.content_hash = pricing_snapshot_content_hash(price)
    db.add_all(
        [
            User(id=req.actor_id, is_active=True),
            Workspace(id=req.workspace_id, organization_id=org, name="unit"),
            OrganizationMembership(organization_id=org, user_id=req.actor_id, role="MEMBER"),
            WorkspaceMembership(
                organization_id=org,
                workspace_id=req.workspace_id,
                user_id=req.actor_id,
                role="DEVELOPER",
            ),
            AgentVersion(
                id=req.agent_version_id,
                workspace_id=req.workspace_id,
                agent_id=uuid4(),
                spec_schema_version=2,
                version_number=1,
                resolved_spec=spec,
                resolved_spec_hash=canonical_json_hash(spec),
                created_by=req.actor_id,
            ),
            price,
        ]
    )
    db.commit()
    return ctx, req.model_copy(
        update={
            "pricing_snapshot_hash": price.content_hash,
            "resolved_spec_hash": canonical_json_hash(spec),
        }
    )


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://")
    _schema(engine)
    monkeypatch.setattr("packages.core.config.settings.get_settings", SimpleNamespace)
    monkeypatch.setattr(EnvironmentBuildIdentityProvider, "get_build_sha", lambda self: "d" * 40)
    monkeypatch.setattr(
        JSONB.Comparator,
        "has_key",
        lambda self, key: func.json_type(self.expr, "$." + key).is_not(None),
    )
    # PostgreSQL-specific UNION with JSONB operators. The fixture has no KB or exclusions.
    monkeypatch.setattr(
        "packages.evaluation.contamination.assert_clean_knowledge", AsyncMock(return_value=None)
    )
    with Session(engine, expire_on_commit=False) as db:
        ctx, req = _seed(db, _request())
        yield db, ctx, req
    engine.dispose()


_locked = plan._freeze_locked


async def _freeze(db, ctx, req):
    # Use real service commits under savepoints. SQLite requires an explicit BEGIN.
    db.commit()
    with db.begin():
        connection = db.connection()
        connection.exec_driver_sql("BEGIN")
        with Session(
            connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as inner:
            work = SimpleNamespace(
                **{
                    name: AsyncMock(wraps=getattr(inner, name))
                    for name in (
                        "execute",
                        "scalar",
                        "scalars",
                        "get",
                        "commit",
                        "flush",
                        "rollback",
                    )
                }
            )
            for name in ("identity_key", "identity_map", "dirty", "add", "add_all"):
                setattr(work, name, getattr(inner, name))
            return await _locked(work, ctx, req)


@pytest.mark.parametrize("channel", ["COACH", "INTERACTIVE_UI", "VOICE"])
@pytest.mark.asyncio
async def test_formal_registration_and_recovery(store, channel):
    db, ctx, req = store
    req = req.model_copy(update={"channel": channel})
    first = await _freeze(db, ctx, req)
    assert first == await _freeze(db, ctx, req)
    assert first["status"] == "RUNNING"
    assert first["required_checks"] == sorted(external.REQUIRED[channel])
    assert first["planned"] == req.case_count
    assert first["exposure_index"] == 1
    assert first["method_hash"] == req.method_hash
    assert first["pricing_snapshot_hash"] == req.pricing_snapshot_hash
    assert [t["case_key"] for t in first["trials"]] == [
        plan.case_key(req, i) for i in range(req.case_count)
    ]
    assert len(set(t["case_execution_key"] for t in first["trials"])) == req.case_count
    run = db.scalars(select(EvaluationExperimentRun)).one()
    assert run.split == "HOLDOUT" and run.purpose == "HOLDOUT_VALIDATION"
    assert run.budget_policy == req.budget()
    assert db.scalars(select(EvaluationExperimentHoldoutExposure)).one().experiment_run_id == run.id
    budget = db.scalars(select(EvaluationHoldoutBudget)).one()
    assert budget.max_exposures == budget.used_exposures == 1
    exp = db.scalars(select(EvaluationExperiment)).one()
    assert exp.spec_json["runtime"]["execution_policy"]["mode"] == "READ_ONLY"
    assert exp.spec_json["variants"][0]["variant_metadata"]["interviewforge-v3"] == req.model_dump(
        mode="json"
    )
    assert db.scalars(select(EvaluationDatasetVersion)).one().status == "PUBLISHED"
    assert db.scalars(select(AgentVersion)).one().resolved_spec_hash == req.resolved_spec_hash
    assert db.scalars(select(PricingSnapshot)).one().content_hash == req.pricing_snapshot_hash
    assert db.scalars(select(EvaluationExperimentCaseResult.status)).all() == ["PENDING"] * 3


def test_only_opaque_items():
    req = _request()
    rows = validate_dataset_items(plan._items(req))
    for index, row in enumerate(rows):
        key = plan.case_key(req, index)
        assert len(key) == 64 and row["case_key"] == key
        assert row["input"] == {"question": key}
        assert row["expected"] == {"answer": "sha256:" + req.paper_hash, "citations": []}
        assert row["split"] == "HOLDOUT"
        assert key != plan.case_key(_request(), index)
    for bad in (True, -1, 3):
        with pytest.raises(ValueError):
            plan.case_key(req, bad)


@pytest.mark.parametrize(
    "invalid",
    [
        {"case_count": 0},
        {"case_count": True},
        {"case_count": 2001},
        {"server_build": "bad"},
        {"channel": "OTHER"},
        {"paper_hash": "text"},
        {"rubric_hash": "invalid"},
        {"cases": ["synthetic"]},
        {"expected": "synthetic"},
        {"max_cost_cny": -1},
        {"ttl_seconds": 59},
        {"ttl_seconds": 86401},
        {"method_hash": "bad"},
    ],
)
def test_input_boundary(invalid):
    with pytest.raises(ValidationError):
        _request(**invalid)


@pytest.mark.asyncio
async def test_no_reexposure_or_mutated_recovery(store):
    db, ctx, req = store
    first = await _freeze(db, ctx, req)
    for change in (
        {"channel": "VOICE"},
        {"request_id": uuid4(), "case_count": 1},
        {"paper_hash": "f" * 64},
        {"rubric_hash": "f" * 64},
        {"agent_version_id": uuid4()},
        {"pricing_snapshot_id": uuid4()},
        {"max_cost_cny": "0"},
        {"ttl_seconds": 60},
        {"server_build": "f" * 40},
        {"client_build": "f" * 40},
        {"method_hash": "f" * 64},
    ):
        with pytest.raises(AgentHubError) as failure:
            await _freeze(db, ctx, req.model_copy(update=change))
        assert failure.value.status_code == 409
    assert first == await _freeze(db, ctx, req)
    assert db.scalar(select(func.count()).select_from(EvaluationDataset)) == 1
    assert db.scalar(select(func.count()).select_from(EvaluationExperimentHoldoutExposure)) == 1


@pytest.mark.asyncio
async def test_recovery_checks_durable_evidence(store):
    db, ctx, req = store
    await _freeze(db, ctx, req)
    exposure = db.scalars(select(EvaluationExperimentHoldoutExposure)).one()
    db.delete(exposure)
    with pytest.raises(AgentHubError):
        await _freeze(db, ctx, req)
    assert db.scalar(select(func.count()).select_from(EvaluationExperimentHoldoutExposure)) == 0
    assert db.scalars(select(EvaluationHoldoutBudget.used_exposures)).one() == 1


@pytest.mark.asyncio
async def test_failure_after_register_is_atomic(store, monkeypatch):
    db, ctx, req = store
    register = external.register

    async def lost(*args):
        assert (await register(*args))["exposure_index"] == 1
        raise RuntimeError("injected")

    with monkeypatch.context() as scoped:
        scoped.setattr(external, "register", lost)
        with pytest.raises(RuntimeError, match="injected"):
            await _freeze(db, ctx, req)
    for model in (
        EvaluationDataset,
        EvaluationDatasetItem,
        EvaluationDatasetVersion,
        EvaluationExperiment,
        EvaluationExperimentVariant,
        EvaluationExperimentRun,
        EvaluationExperimentCaseResult,
        EvaluationHoldoutBudget,
        EvaluationExperimentHoldoutExposure,
    ):
        assert db.scalar(select(func.count()).select_from(model)) == 0
    assert (await _freeze(db, ctx, req))["exposure_index"] == 1


@pytest.mark.asyncio
async def test_wrong_mirrors_or_build_roll_back(store):
    db, ctx, req = store
    for change in (
        {"pricing_snapshot_hash": "f" * 64},
        {"resolved_spec_hash": "f" * 64},
        {"server_build": "f" * 40},
        {"fallback_pricing_snapshot_ids": (uuid4(),)},
    ):
        with pytest.raises(AgentHubError):
            await _freeze(db, ctx, req.model_copy(update=change))
        assert db.scalar(select(func.count()).select_from(EvaluationDataset)) == 0
    assert db.scalar(select(func.count()).select_from(EvaluationExperimentRun)) == 0


@pytest.mark.asyncio
async def test_cross_workspace_references_and_request_namespace(store):
    db, ctx, req = store
    other_ctx, other = _seed(db, _request(request_id=req.request_id))
    first = await _freeze(db, ctx, req)
    for change in (
        {"pricing_snapshot_id": req.pricing_snapshot_id},
        {"agent_version_id": req.agent_version_id},
    ):
        with pytest.raises(AgentHubError) as error:
            await _freeze(db, other_ctx, other.model_copy(update=change))
        assert error.value.status_code == 404
    second = await _freeze(db, other_ctx, other)
    assert first["run_id"] != second["run_id"]
    assert first["trials"][0]["case_key"] != second["trials"][0]["case_key"]
    assert first == await _freeze(db, ctx, req)


@pytest.mark.asyncio
async def test_recheck_actor_on_recovery(store):
    db, ctx, req = store
    await _freeze(db, ctx, req)
    membership = db.scalars(select(WorkspaceMembership)).one()
    membership.role = "VIEWER"
    with pytest.raises(AgentHubError) as error:
        await _freeze(db, ctx, req)
    assert error.value.status_code == 403
    membership.role = "DEVELOPER"
    db.get(User, req.actor_id).is_active = False
    with pytest.raises(AgentHubError) as error:
        await _freeze(db, ctx, req)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_transaction_boundary(store, monkeypatch):
    db, ctx, req = store
    for change in ({"workspace_id": uuid4()}, {"actor_id": uuid4()}):
        with pytest.raises(AgentHubError):
            await plan.freeze_plan(None, context=ctx, request=req.model_copy(update=change))
    with pytest.raises(AgentHubError):
        await plan.freeze_plan(
            None, context=ctx.model_copy(update={"permissions": set()}), request=req
        )
    with pytest.raises(ValueError, match="fresh"):
        await plan.freeze_plan(
            SimpleNamespace(in_transaction=lambda: True), context=ctx, request=req
        )
    conn = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        get_isolation_level=AsyncMock(return_value="READ COMMITTED"),
        execute=AsyncMock(),
    )
    events = []

    @asynccontextmanager
    async def begin():
        events.append("begin")
        try:
            yield
        except Exception:
            events.append("rollback")
            raise
        events.append("commit")

    @asynccontextmanager
    async def nested(**kwargs):
        assert kwargs == dict(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        statement, params = conn.execute.await_args.args
        assert "pg_advisory_xact_lock" in str(statement)
        assert params["scope"] == f"interviewforge-v3:{req.workspace_id}"
        events.append("locked")
        yield db

    outer = SimpleNamespace(
        in_transaction=lambda: False, begin=begin, connection=AsyncMock(return_value=conn)
    )
    monkeypatch.setattr(plan, "AsyncSession", nested)
    monkeypatch.setattr(plan, "_freeze_locked", _freeze)
    assert (await plan.freeze_plan(outer, context=ctx, request=req))["exposure_index"] == 1
    with pytest.raises(AgentHubError):
        await plan.freeze_plan(
            outer, context=ctx, request=req.model_copy(update={"request_id": uuid4()})
        )
    assert events == ["begin", "locked", "commit", "begin", "locked", "rollback"]
    conn.get_isolation_level.return_value = "REPEATABLE READ"
    with pytest.raises(ValueError, match="READ COMMITTED"):
        await plan.freeze_plan(outer, context=ctx, request=req)
