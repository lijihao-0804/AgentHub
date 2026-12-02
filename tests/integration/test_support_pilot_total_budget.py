"""The API and formal Worker charge the same PostgreSQL pilot budget."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.app import create_app
from apps.worker.tasks import evaluation as worker
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_budget_ledger import (
    RunBudgetAttempt,
    RunBudgetAttemptKind,
    RunBudgetLedger,
    RunBudgetLedgerError,
    RunBudgetReservationBasis,
)
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.support_pilot_budget import (
    SupportPilotBalance,
    bind_support_pilot_run,
    read_support_pilot_balances,
)
from packages.evaluation import support_pilot_dev
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelResponse, ModelUsage
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.pilot_budget_models import (
    SupportPilotBudget,
    SupportPilotReceipt,
    SupportPilotRun,
)
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from scripts.reconcile_case_budget import VerifiedBillLine, reconcile
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_case_budget_ledger import (
    db_resources as db_resources,
)
from tests.integration.test_case_budget_ledger import (
    migrated_database as migrated_database,
)
from tests.integration.test_case_budget_ledger import (
    pytestmark as pytestmark,
)
from tests.integration.test_case_budget_worker import _install_provider, _worker_case


@pytest.mark.asyncio
async def test_support_pilot_shares_stage_limits_and_stops_after_unknown(
    db_resources, monkeypatch, tmp_path
) -> None:
    _, factory = db_resources
    setup = await _worker_case(factory, monkeypatch, tmp_path, cap="0.02", holdout=True)
    settings = worker.get_settings().model_copy(update={"run_execution_in_worker": False})
    registry = load_case_budget_registry(settings.evaluation_case_budget_attestations_path)
    proof = registry.get(registry.attestation_ids[0])
    assert proof is not None
    monkeypatch.setattr(support_pilot_dev, "get_settings", lambda: settings)
    workspace = setup.run.workspace_id
    async with factory() as session, session.begin():
        session.add(SupportPilotBudget(workspace_id=workspace, attestation_id=proof.identity))

    class Provider:
        calls = 0
        empty = False

        async def complete(self, profile, credential, request):
            self.calls += 1
            async with factory() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(RunBudgetAttempt)
                        .where(RunBudgetAttempt.workspace_id == workspace)
                    )
                    == self.calls
                )
            return ModelResponse(
                content="" if self.empty else "Please provide a customer reference.",
                provider=proof.route.provider,
                model=proof.route.model,
                usage=ModelUsage(input_tokens=10, output_tokens=4, total_tokens=14),
                provider_response_id=f"synthetic-receipt-{self.calls}",
            )

    provider = Provider()
    _install_provider(monkeypatch, provider)
    async with factory() as session:
        gateway = SqlAlchemyModelGateway(session, adapter=provider)
        with pytest.raises(ModelAttemptBudgetError) as unbound:
            await gateway.generate(
                setup.context,
                setup.base["profile"].id,
                ModelRequest((ModelMessage("user", "Unbound synthetic request."),)),
            )
        assert unbound.value.code == "SUPPORT_PILOT_BINDING_REQUIRED"
    assert provider.calls == 0
    runtime = AgentRunService(
        factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter=provider),
    )
    app = create_app(settings)
    app.state.db_session_factory = factory
    app.state.agent_run_service = runtime
    prefix = f"/api/v1/workspaces/{workspace}"
    agent_id = setup.base["version"].agent_id
    async with _client(app, setup.base["user"].id, settings) as client:
        thread = await client.post(
            f"{prefix}/agents/{agent_id}/threads", json={"kind": "support", "title": "Pilot DEV"}
        )
        assert thread.status_code == 201, thread.text
        turns = f"{prefix}/threads/{thread.json()['id']}/turns"
        payload = {"input_text": "Check a synthetic repair request.", "client_token": "pilot-dev"}
        first = await client.post(turns, json=payload)
        assert first.status_code == 201, first.text
        duplicate = await client.post(turns, json=payload)
        assert duplicate.json()["run_id"] == first.json()["run_id"]
        assert provider.calls == 1
        streamed = await client.post(
            f"{turns}/stream", json={**payload, "client_token": "pilot-sse"}
        )
        assert streamed.status_code == 200, streamed.text
        assert provider.calls == 2

    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        result = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == setup.run.id
            )
        )
        assert result.status == "SUCCEEDED", (result.failure_code, result.safe_failure_message)
        assert result.observation["stop_reason"] == "goal_met"
        stages = set(
            await session.scalars(
                select(SupportPilotRun.stage).where(SupportPilotRun.workspace_id == workspace)
            )
        )
        assert stages == {"DEV", "HOLDOUT"}
        assert (
            await session.scalar(
                select(func.count())
                .select_from(SupportPilotReceipt)
                .where(SupportPilotReceipt.workspace_id == workspace)
            )
            == 4
        )
        assert provider.calls == 4
        before_metering = await read_support_pilot_balances(session, workspace)
        assert all(
            balance.held > 0 and balance.estimated == 0 for balance in before_metering.values()
        )

    async with factory() as session, session.begin():
        pilot = await session.get(SupportPilotBudget, workspace)
        pilot.metered_basis = proof.basis_identity
        pilot.metered_input_rate = proof.input_price_per_1m
        pilot.metered_output_rate = proof.output_price_per_1m
        metered = await read_support_pilot_balances(session, workspace)
        expected = SupportPilotBalance(Decimal(0), Decimal("0.00000360"), Decimal(0), 0)
        assert metered == {"DEV": expected, "HOLDOUT": expected}

    explicit_path = f"{prefix}/agent-versions/{setup.base['version'].id}/runs"
    explicit_input = {"input_text": "Check this published synthetic support version."}
    async with _client(app, setup.base["user"].id, settings) as client:
        ungated = await client.post(explicit_path, json=explicit_input)
        assert ungated.status_code == 409, ungated.text
        assert provider.calls == 4
        async with factory() as session:
            policy = await EvaluationReleaseGateService().create_policy(
                session,
                context=setup.context,
                name="Pilot explicit version gate",
                description=None,
                policy_json={"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]},
            )
        enabled = await client.post(
            f"{prefix}/agents/{agent_id}/release/enable", json={"policy_id": str(policy.id)}
        )
        assert enabled.status_code == 200, enabled.text
        explicit = await client.post(explicit_path, json=explicit_input)
        assert explicit.status_code == 201, explicit.text
        assert explicit.json()["status"] == "SUCCEEDED"
        assert explicit.json()["agent_version_id"] == str(setup.base["version"].id)
        assert provider.calls == 5

        provider.empty = True
        rejected = await client.post(explicit_path, json=explicit_input)
        assert rejected.status_code == 201, rejected.text
        assert rejected.json()["status"] == "FAILED"
        assert rejected.json()["failure_code"] == "MODEL_BAD_RESPONSE"
        assert provider.calls == 6
        async with factory() as session:
            dev = (await read_support_pilot_balances(session, workspace))["DEV"]
            assert dev == SupportPilotBalance(Decimal(0), Decimal("0.00000720"), Decimal(0), 0)

    ledger = RunBudgetLedger()
    run_ids = []
    for _ in range(3):
        async with factory() as session, session.begin():
            run_id = uuid4()
            session.add(
                AgentRun(
                    id=run_id,
                    workspace_id=workspace,
                    agent_version_id=setup.base["version"].id,
                    input_text="Synthetic budget concurrency check.",
                    created_by=setup.base["user"].id,
                    execution_owner=uuid4().hex,
                    execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=2),
                )
            )
            await session.flush()
            await ledger.create_account(
                session,
                workspace_id=workspace,
                run_id=run_id,
                limit_amount=Decimal("6"),
                currency="CNY",
            )
            await bind_support_pilot_run(
                session, workspace_id=workspace, run_id=run_id, stage="DEV"
            )
            run_ids.append(run_id)

    async def reserve(run_id, amount):
        async with factory() as session, session.begin():
            return await RunBudgetLedger().reserve(
                session,
                workspace_id=workspace,
                run_id=run_id,
                attempt_identity="synthetic-check",
                attempt_kind=RunBudgetAttemptKind.MAIN_MODEL,
                amount=Decimal(amount),
                currency="CNY",
                reservation_basis=RunBudgetReservationBasis.CONSERVATIVE_MAXIMUM,
            )

    competing = await asyncio.gather(
        *(reserve(run_id, "4") for run_id in run_ids[:2]), return_exceptions=True
    )
    [denied] = [result for result in competing if isinstance(result, RunBudgetLedgerError)]
    assert denied.code == "SUPPORT_PILOT_INSUFFICIENT_FUNDS"
    [retained] = [result for result in competing if not isinstance(result, Exception)]
    # A new session after execution lease expiry sees the retained commit and stops.
    async with factory() as session, session.begin():
        run = await session.get(AgentRun, retained.attempt.run_id)
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(RunBudgetLedgerError) as blocked:
        await reserve(run_ids[2], "1")
    assert blocked.value.code == "SUPPORT_PILOT_RECONCILIATION_REQUIRED"
    async with factory() as session, session.begin():
        balances = await read_support_pilot_balances(session, workspace)
        dev = balances["DEV"]
        assert dev == SupportPilotBalance(Decimal(0), Decimal("0.00000720"), Decimal(4), 1)
        pilot = await session.get(SupportPilotBudget, workspace)
        pilot.prior_metered_bases = [proof.basis_identity]
        pilot.attestation_id = "new-proof"
        pilot.metered_basis = "new-metered-basis"
        assert await read_support_pilot_balances(session, workspace) == balances
    bill = VerifiedBillLine(
        workspace_id=workspace,
        agent_run_id=retained.attempt.run_id,
        attempt_identity=retained.attempt.attempt_identity,
        billed_amount="0.10",
        bill_line_reference=f"synthetic-invoice-{uuid4()}",
        currency="CNY",
    )
    async with factory() as session, session.begin():
        assert (await reconcile(session, bill))["posted"]
        assert not (await reconcile(session, bill))["posted"]
    assert (await reserve(run_ids[2], "5")).created
    assert provider.calls == 6
