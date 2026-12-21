"""C05: interrupt case-ledger writes after flush, before the caller commits."""

from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from packages.agent_runtime.run_budget_ledger import (
    RunBudgetAccount,
    RunBudgetAttemptStatus,
    RunBudgetSettlementEvidence,
)
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.case_budget_ledger import CaseBudgetLedger
from packages.evaluation.case_budget_models import (
    CaseBudgetResponseObservation,
    CaseBudgetRunBinding,
)
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity, InteractiveLifecycle
from packages.evaluation.models import EvaluationDatasetItem
from packages.evaluation.runner import ExperimentRunner
from scripts.reconcile_case_budget import VerifiedBillLine, reconcile
from tests.integration.test_case_budget_ledger import (
    BudgetCaseFixture,
    _cny_pricing,
    _reserve,
    db_resources,
    migrated_database,
    pytestmark,
)
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _manager_context, _published_version
from tests.support.ae6b_lifecycle import (
    OwnedLifecycleCase,
    create_bound_episode_turn,
    interactive_item,
    reserve_episode,
)

__all__ = ["db_resources", "migrated_database", "pytestmark"]


class InterruptedBeforeCommit(Exception):
    pass


@pytest_asyncio.fixture
async def prepared_case(db_resources):
    """Bind one synthetic turn without dispatch or a global pricing override."""
    _, factory = db_resources
    label = f"rollback-{uuid4().hex}"
    async with factory() as session:
        base = await _seed(session, label=label)
        context = _manager_context(base)
        _, dataset = await _published_version(session, base, items=[interactive_item(label)])
        price = await _cny_pricing(session, base)
        service = ExperimentService(StaticBuildIdentityProvider("1" * 40))
        experiment = await service.create_experiment(
            session,
            context=context,
            name=label,
            description=None,
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
        )
        variant = await service.add_variant(
            session,
            context=context,
            experiment_id=experiment.id,
            label="interactive",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=price.id,
            ordinal=0,
        )
        await service.finalize_experiment(session, context=context, experiment_id=experiment.id)
        run, _ = await service.create_run(session, context=context, experiment_id=experiment.id)
        runner = ExperimentRunner(factory)
        assert await runner.prepare_run(session, run_id=run.id) == 1
        assert await runner.claim_run(session, run_id=run.id, owner=label, lease_seconds=1800)
        case = await runner.claim_case(session, run_id=run.id, owner=label)
        assert case is not None and case.lease_generation is not None
        identity = CaseExecutionIdentity(
            workspace_id=case.workspace_id,
            run_id=run.id,
            case_id=case.id,
            variant_id=variant.id,
            item_id=case.dataset_item_id,
            repetition_index=case.repetition_index,
            owner=label,
            generation=case.lease_generation,
        )
        item = await session.get(EvaluationDatasetItem, identity.item_id)
        assert item is not None
        owned = OwnedLifecycleCase(base, context, run, variant, item, case, identity)
    lifecycle = InteractiveLifecycle(factory)
    episode = await reserve_episode(lifecycle, owned)
    await lifecycle.create_fixture(identity)
    turn = await create_bound_episode_turn(factory, owned, episode, opening=label)
    return BudgetCaseFixture(owned, episode, (turn,))


async def _open_accounts(session, fixture):
    ledger = CaseBudgetLedger()
    identity = fixture.owned.identity
    run_id = fixture.turns[0].run.id
    case_key = dict(workspace_id=identity.workspace_id, case_id=identity.case_id)
    parent, created = await ledger.create_case_account(
        session,
        **case_key,
        currency="CNY",
        limit_amount=Decimal("2"),
        provider_egress_policy_version="provider_egress_test_v1",
        provider_base_url=None,
    )
    assert created
    _, bound = await ledger.create_case_run_binding(
        session,
        **case_key,
        turn_index=0,
        evaluation_run_id=identity.run_id,
        agent_run_id=run_id,
        dispatch_owner=identity.owner,
        dispatch_generation=identity.generation,
    )
    assert bound
    await ledger.create_account(
        session,
        **case_key,
        run_id=run_id,
        currency="CNY",
        limit_amount=parent.limit_amount,
    )
    await session.flush()
    return parent


@pytest.mark.asyncio
async def test_account_and_binding_creation_roll_back_together(db_resources, prepared_case):
    _, factory = db_resources
    identity = prepared_case.owned.identity
    run_key = dict(workspace_id=identity.workspace_id, run_id=prepared_case.turns[0].run.id)
    with pytest.raises(InterruptedBeforeCommit):
        async with factory.begin() as session:
            await _open_accounts(session, prepared_case)
            assert await session.get(RunBudgetAccount, run_key) is not None
            raise InterruptedBeforeCommit

    async with factory.begin() as session:
        assert (
            await CaseBudgetLedger().find_case_account(
                session, workspace_id=identity.workspace_id, case_id=identity.case_id
            )
            is None
        )
        assert (
            await session.scalar(
                select(CaseBudgetRunBinding).filter_by(
                    workspace_id=identity.workspace_id, case_id=identity.case_id
                )
            )
            is None
        )
        assert await session.get(RunBudgetAccount, run_key) is None
        await _open_accounts(session, prepared_case)


@pytest.mark.asyncio
async def test_unknown_hold_survives_observation_and_bill_interruptions(
    db_resources, prepared_case
):
    _, factory = db_resources
    ledger = CaseBudgetLedger()
    async with factory.begin() as session:
        parent = await _open_accounts(session, prepared_case)
    run_key = dict(workspace_id=parent.workspace_id, run_id=prepared_case.turns[0].run.id)
    attempt = dict(**run_key, attempt_identity="attempt-1")
    await _reserve(
        factory,
        prepared_case,
        0,
        attempt_identity=attempt["attempt_identity"],
        case_attempt_identity="turn-0:round-1",
        amount=Decimal("1"),
    )
    async with factory.begin() as session:
        await ledger.mark_unknown_outcome(session, **attempt)

    async def observe(session):
        return await ledger.record_response_observation(
            session,
            **attempt,
            observation_identity="late-response",
            provider=parent.provider,
            model=parent.model,
            provider_egress_policy_version=parent.provider_egress_policy_version,
            provider_base_url=parent.provider_base_url,
            input_tokens=10,
            output_tokens=2,
            total_tokens=12,
            cached_tokens=0,
            cost_amount=Decimal("0.01"),
            cost_currency="CNY",
        )

    async def check(session, *, settled, observation_id):
        account = await ledger.get_case_account(
            session, workspace_id=parent.workspace_id, case_id=parent.case_id
        )
        child = await ledger.get_account(session, **run_key)
        expected = (0, Decimal("0.25")) if settled else (1, 0)
        assert (account.reserved_amount, account.settled_amount) == expected
        assert (child.reserved_amount, child.settled_amount) == expected
        ids = await session.scalars(select(CaseBudgetResponseObservation.id).filter_by(**attempt))
        assert ids.all() == ([] if observation_id is None else [observation_id])
        row = await ledger.get_attempt(session, **attempt)
        if settled:
            assert row.status is RunBudgetAttemptStatus.SETTLED
            assert row.settlement_evidence is RunBudgetSettlementEvidence.PROVIDER_BILL
            assert row.settlement_amount == Decimal("0.25")
            assert row.settlement_evidence_identity and row.settled_at
        else:
            assert row.status is RunBudgetAttemptStatus.UNKNOWN_OUTCOME
            assert row.reserved_amount == 1
            assert (
                row.settlement_amount is row.settlement_evidence_identity is row.settled_at is None
            )
        return row

    with pytest.raises(InterruptedBeforeCommit):
        async with factory.begin() as session:
            pending, created = await observe(session)
            assert created
            await session.flush()
            await check(session, settled=False, observation_id=pending.id)
            raise InterruptedBeforeCommit
    async with factory.begin() as session:
        await check(session, settled=False, observation_id=None)
        saved, created = await observe(session)
        assert created

    bill = VerifiedBillLine(
        workspace_id=parent.workspace_id,
        case_id=parent.case_id,
        turn_index=0,
        agent_run_id=run_key["run_id"],
        attempt_identity=attempt["attempt_identity"],
        bill_line_reference=f"synthetic:{parent.case_id}:line-1",
        currency="CNY",
        billed_amount="0.25",
    )
    with pytest.raises(InterruptedBeforeCommit):
        async with factory.begin() as session:
            assert (await reconcile(session, bill))["posted"] is True
            await session.flush()
            await check(session, settled=True, observation_id=saved.id)
            raise InterruptedBeforeCommit
    async with factory.begin() as session:
        await check(session, settled=False, observation_id=saved.id)
        assert (await reconcile(session, bill))["posted"] is True
        posted = await check(session, settled=True, observation_id=saved.id)

    # A lost acknowledgement may replay both records after a successful commit.
    async with factory.begin() as session:
        assert await observe(session) == (saved, False)
        assert (await reconcile(session, bill))["posted"] is False
    async with factory() as session:
        assert await check(session, settled=True, observation_id=saved.id) == posted
