"""The API and formal Worker charge the same PostgreSQL pilot budget."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from apps.api.app import create_app
from apps.run_policies import run_policies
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
        missing_receipt = False
        unknown = False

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
            if self.unknown:
                raise TimeoutError("synthetic provider outcome is unknown")
            return ModelResponse(
                content="" if self.empty else "Please provide a customer reference.",
                provider=proof.route.provider,
                model=proof.route.model,
                usage=ModelUsage(input_tokens=10, output_tokens=4, total_tokens=14),
                provider_response_id=(
                    None if self.missing_receipt else f"synthetic-receipt-{self.calls}"
                ),
            )

    provider = Provider()
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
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
        **run_policies(),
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
                context=setup.context.model_copy(
                    update={"permissions": setup.context.permissions | {"manage_release"}}
                ),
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

        provider.empty = False
        provider.missing_receipt = True
        missing_receipt = await client.post(explicit_path, json=explicit_input)
        assert missing_receipt.status_code == 201, missing_receipt.text
        assert missing_receipt.json()["status"] == "SUCCEEDED"
        assert missing_receipt.json()["final_output"]
        assert provider.calls == 7
        async with factory() as session:
            dev = (await read_support_pilot_balances(session, workspace))["DEV"]
            attempt = await session.scalar(
                select(RunBudgetAttempt).where(
                    RunBudgetAttempt.workspace_id == workspace,
                    RunBudgetAttempt.run_id == UUID(missing_receipt.json()["id"]),
                )
            )
            assert attempt is not None
            assert attempt.status == "RESERVED"
            assert dev.held == attempt.reserved_amount
            assert dev.unconfirmed_attempts == 1
            assert dev.blocking_attempts == 0

        provider.missing_receipt = False
        continued = await client.post(explicit_path, json=explicit_input)
        assert continued.status_code == 201, continued.text
        assert continued.json()["status"] == "SUCCEEDED"
        assert provider.calls == 8

        provider.unknown = True
        unknown = await client.post(explicit_path, json=explicit_input)
        assert unknown.status_code == 201, unknown.text
        assert unknown.json()["status"] == "NEEDS_ATTENTION"
        assert unknown.json()["failure_code"] == "RUN_BUDGET_RECONCILIATION_REQUIRED"
        assert provider.calls == 9

        provider.unknown = False
        blocked = await client.post(explicit_path, json=explicit_input)
        assert blocked.status_code == 201, blocked.text
        assert blocked.json()["failure_code"] == "SUPPORT_PILOT_RECONCILIATION_REQUIRED"
        assert provider.calls == 9

    async with factory() as session:
        unknown_attempt = await session.scalar(
            select(RunBudgetAttempt).where(
                RunBudgetAttempt.workspace_id == workspace,
                RunBudgetAttempt.run_id == UUID(unknown.json()["id"]),
            )
        )
        assert unknown_attempt is not None
        assert unknown_attempt.status == "UNKNOWN_OUTCOME"
    bill = VerifiedBillLine(
        workspace_id=workspace,
        agent_run_id=unknown_attempt.run_id,
        attempt_identity=unknown_attempt.attempt_identity,
        billed_amount="0.00000001",
        bill_line_reference=f"synthetic-invoice-{uuid4()}",
        currency="CNY",
    )
    async with factory() as session, session.begin():
        assert (await reconcile(session, bill))["posted"]
    async with factory() as session, session.begin():
        assert not (await reconcile(session, bill))["posted"]

    run_ids = []
    ledger = RunBudgetLedger()
    for index in range(2):
        async with factory() as session, session.begin():
            run_id = uuid4()
            session.add(
                AgentRun(
                    id=run_id,
                    workspace_id=workspace,
                    agent_version_id=setup.base["version"].id,
                    input_text=f"Synthetic budget check {index}.",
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

    async def reserve(run_id, amount, identity):
        async with factory() as session, session.begin():
            return await ledger.reserve(
                session,
                workspace_id=workspace,
                run_id=run_id,
                attempt_identity=identity,
                attempt_kind=RunBudgetAttemptKind.MAIN_MODEL,
                amount=Decimal(amount),
                currency="CNY",
                reservation_basis=RunBudgetReservationBasis.CONSERVATIVE_MAXIMUM,
            )

    async with factory() as session, session.begin():
        pilot = await session.get(SupportPilotBudget, workspace)
        pilot.metered_basis = None
        pilot.metered_input_rate = None
        pilot.metered_output_rate = None
    with pytest.raises(RunBudgetLedgerError) as unmetered_blocked:
        await reserve(run_ids[0], "0.01", "unmetered-missing-receipt")
    assert unmetered_blocked.value.code == "SUPPORT_PILOT_RECONCILIATION_REQUIRED"
    async with factory() as session, session.begin():
        pilot = await session.get(SupportPilotBudget, workspace)
        pilot.metered_basis = proof.basis_identity
        pilot.metered_input_rate = proof.input_price_per_1m
        pilot.metered_output_rate = proof.output_price_per_1m
    competing = await asyncio.gather(
        reserve(run_ids[0], "4", "concurrent-a"),
        reserve(run_ids[1], "4", "concurrent-b"),
        return_exceptions=True,
    )
    [denied] = [result for result in competing if isinstance(result, RunBudgetLedgerError)]
    assert denied.code == "SUPPORT_PILOT_INSUFFICIENT_FUNDS"
    [retained] = [result for result in competing if not isinstance(result, Exception)]
    retained_bill = VerifiedBillLine(
        workspace_id=workspace,
        agent_run_id=retained.attempt.run_id,
        attempt_identity=retained.attempt.attempt_identity,
        billed_amount="0.10",
        bill_line_reference=f"synthetic-retained-invoice-{uuid4()}",
        currency="CNY",
    )
    async with factory() as session, session.begin():
        assert (await reconcile(session, retained_bill))["posted"]
    async with factory() as session, session.begin():
        assert not (await reconcile(session, retained_bill))["posted"]
