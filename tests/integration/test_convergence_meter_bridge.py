"""Only tests.support.isolated. One synthetic formal slot, never sent to a provider."""

import os
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.services import TenantService
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import EvaluationHoldoutBudget
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
)
from packages.evaluation.runner import ExperimentRunner
from scripts.ctx43_panel import digest
from scripts.ctx_block_bridge import FrozenSlot, recover_scores
from scripts.ctx_blocks import BlockLedger
from tests.integration.test_eval_holdout_enforced_p3 import db_factory, migrated_database
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _item, _pricing, _published_version
from tests.support.worker_guard import validate

__all__ = ["db_factory", "migrated_database"]
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Fail closed before the module's migration fixture can open a database.
if not os.getenv("AGENTHUB_TEST_ISOLATION_ID"):
    pytest.skip("requires tests.support.isolated", allow_module_level=True)
validate(os.environ)


async def _register(session, base, context):
    item = _item("bridge", split="HOLDOUT", ordinal=0)
    item.update(
        category="PREFIX_REGRESSION",
        input={"prefix_messages": [{"role": "user", "content": "Synthetic check"}]},
        expected={"acceptable_actions": ["read"]},
    )
    _, version = await _published_version(session, base, items=[item])
    pricing = await _pricing(session, base)
    service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
    # REAL_PROVIDER is the required registration mode. Never claim or execute this run.
    exp = await service.create_experiment(
        session,
        context=context,
        name="Synthetic bridge",
        description=None,
        dataset_version_id=version.id,
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        evidence_level="REAL_PROVIDER",
        budget_policy={"holdout_max_exposures": 1},
    )
    variant = await service.add_variant(
        session,
        context=context,
        experiment_id=exp.id,
        label="candidate",
        ordinal=0,
        agent_version_id=base["version"].id,
        pricing_snapshot_id=pricing.id,
        variant_metadata={"protocol": "ctx50-evidence-v1", "scorer": "ctx43_trial"},
    )
    await service.finalize_experiment(session, context=context, experiment_id=exp.id)
    run, exposure = await service.create_run(session, context=context, experiment_id=exp.id)
    assert exposure == 1
    return run, variant.variant_hash, digest(item["input"])


async def test_recovery_rechecks_workspace_and_live_membership(db_factory, tmp_path):
    async with db_factory() as session:
        base = await _seed(session, label="meter")
        org = base["organization_id"]
        first = base["workspace_id"]
        other = Workspace(organization_id=org, name="Second workspace")
        email = f"{uuid4().hex}@example.test"
        actor = User(email=email, normalized_email=email, password_hash="not-used")
        session.add_all([other, actor])
        await session.flush()
        session.add(OrganizationMembership(organization_id=org, user_id=actor.id, role="MEMBER"))
        await session.flush()
        for workspace in (first, other.id):
            session.add(
                WorkspaceMembership(
                    organization_id=org, workspace_id=workspace, user_id=actor.id, role="DEVELOPER"
                )
            )
        await session.commit()
        principal = base["context"].organization.principal.model_copy(
            update={"user_id": str(actor.id)}
        )

    async def live(workspace):
        async with db_factory() as session:
            return (
                await TenantService().get_workspace_access(
                    session, principal=principal, workspace_id=workspace
                )
            ).context

    original, foreign = await live(first), await live(other.id)
    assert original.user_id == foreign.user_id
    assert {"evaluation_manage", "evaluation_run"} <= original.permissions == foreign.permissions
    async with db_factory() as session:
        run, variant_hash, input_hash = await _register(session, base, original)
        assert await ExperimentRunner(db_factory).prepare_run(session, run_id=run.id) == 1
        case = (
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id
                )
            )
        ).one()
        assert case.status == "PENDING"
        slot = FrozenSlot(case.id, 0, "candidate", 0, variant_hash, input_hash)

    async def snapshot():
        workspaces = (first, other.id)
        event = EvaluationExperimentHoldoutExposure
        budget = EvaluationHoldoutBudget
        result = EvaluationExperimentCaseResult
        async with db_factory() as session:
            events = await session.execute(
                select(event.id, event.workspace_id, event.exposure_index).where(
                    event.workspace_id.in_(workspaces)
                )
            )
            counters = await session.execute(
                select(budget.id, budget.workspace_id, budget.used_exposures).where(
                    budget.workspace_id.in_(workspaces)
                )
            )
            meter = await session.execute(
                select(
                    result.status,
                    result.input_tokens,
                    result.output_tokens,
                    result.total_tokens,
                    result.cost_currency,
                    result.cost_amount,
                ).where(result.id == slot.case_id)
            )
            return events.one(), counters.one(), meter.one()

    before = await snapshot()
    assert before[0][1:] == before[1][1:] == (first, 1)
    request = "synthetic-candidate"
    key = sha256(request.encode()).hexdigest()
    with BlockLedger(
        tmp_path / "meter", manifest=run.experiment_spec_hash, requests=(request,), block_size=1
    ) as ledger:
        assert ledger.expose()
        ledger.reserve(request, input_bytes=512, max_tokens=160)
        assert ledger.dispatch(request, authorize=lambda: "evaluation_run" in original.permissions)
        ledger.settle(request, input_tokens=125, output_tokens=11)
        state = ledger.status(), ledger.read_attempt(key)
        assert state[0]["settled_without_receipt"] == 1
        assert state[0]["exposures"] == state[0]["dispatched"] == 1

        async def recover(context):
            return await recover_scores(
                db_factory,
                context,
                run_id=run.id,
                spec_hash=run.experiment_spec_hash,
                plan=[slot],
                request_ids={slot.case_id: request},
                receipts=[],
                ledger=ledger,
            )

        # Same IDs, same actor, same input. Only the live authority changes.
        assert await recover(original) == {"planned": 1, "verified": 0, "missing": 1}
        assert (ledger.status(), ledger.read_attempt(key)) == state
        assert await snapshot() == before
        with pytest.raises(ValueError, match="Inconsistent native score binding"):
            await recover(foreign)
        assert (ledger.status(), ledger.read_attempt(key)) == state
        assert await snapshot() == before

        async with db_factory() as session:
            membership = await session.get(
                WorkspaceMembership, {"workspace_id": first, "user_id": actor.id}
            )
            membership.role = "VIEWER"
            await session.commit()
        assert "evaluation_run" not in (await live(first)).permissions
        with pytest.raises(ValueError, match="Inconsistent native score binding"):
            await recover(original)
        assert (ledger.status(), ledger.read_attempt(key)) == state
        assert await snapshot() == before
