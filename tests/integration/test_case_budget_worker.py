"""The formal worker and SQL gateway with a local, synthetic provider billing contract."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.run_policies import run_policies
from apps.worker.tasks import evaluation as worker
from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount, RunBudgetAttempt
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals.models import Approval
from packages.control_plane.models import OrganizationMembership, User
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_adapter import CaseBudgetAttemptAdapter
from packages.evaluation.case_budget_ledger import CaseBudgetLedger
from packages.evaluation.case_budget_models import (
    CaseBudgetAccount,
    CaseBudgetResponseObservation,
    CaseBudgetRunBinding,
)
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisode,
    InteractiveEpisodeTurn,
)
from packages.evaluation.policy import EvaluationDispatchDecision, EvaluationRunBinding
from packages.evaluation.thread_adapter import ThreadProtection
from packages.model_gateway.contracts import CostEstimate, ModelResponse, ModelToolCall, ModelUsage
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.models import ProviderCredential
from packages.threads.service import ThreadService
from packages.tools.models import Customer, Ticket
from scripts.bootstrap_checkpoint import bootstrap
from tests.integration.test_case_budget_gateway import (
    ROUTE_BASE_URL,
    ROUTE_MODEL,
    ROUTE_PROVIDER,
    _install_new_published_route,
)
from tests.integration.test_case_budget_ledger import (
    TEST_DATABASE_URL,
    _cny_pricing,
    db_resources,
    migrated_database,
    pytestmark,
)
from tests.support import ae6b_lifecycle

__all__ = ["db_resources", "migrated_database", "pytestmark"]

MAX_INPUT = 8192
HOLD = Decimal("0.00082080")  # 8192 synthetic input tokens at .10, 8 output at .20 / million.
_TICKET_TOOL = {
    "kind": "builtin",
    "identity": "create_ticket",
    "description": "Create a synthetic ticket.",
    "effect": "WRITE",
    "risk_level": "HIGH",
    "approval_policy": "ALWAYS",
    "input_schema": {
        "type": "object",
        "properties": {"customer_ref": {"type": "string"}, "subject": {"type": "string"}},
        "required": ["customer_ref", "subject"],
        "additionalProperties": False,
    },
}
_QUERY_TOOL = {
    "kind": "builtin",
    "identity": "query_customer",
    "description": "Look up the synthetic customer.",
    "effect": "READ",
    "risk_level": "LOW",
    "approval_policy": "NEVER",
    "input_schema": {
        "type": "object",
        "properties": {"customer_ref": {"type": "string"}},
        "required": ["customer_ref"],
        "additionalProperties": False,
    },
}


@pytest.fixture(scope="module", autouse=True)
def _worker_checkpoints(migrated_database: None) -> None:
    # The ledger fixture validates the isolated URL and runs business migrations.
    # The real worker also needs the separate deployment-time LangGraph schema.
    bootstrap(TEST_DATABASE_URL)


def _item(cap: str | None, *, ordinal: int = 0):
    item = ae6b_lifecycle.interactive_item(
        f"worker-budget-{uuid4().hex}",
        ordinal=ordinal,
        assertions={"min_turns": 2, "ticket_count": 0},
    )
    if cap is not None:
        item["input"]["max_cost_cny"] = cap
    return item


async def _worker_case(
    factory, monkeypatch, tmp_path, *, cap, mismatch=None, decision=None, holdout=False,
    attempt_limit=None,
    with_lookup=False,
    require_followup=False, sandbox_writes: bool = False,
):
    _install_new_published_route(
        monkeypatch, tool_spec=_TICKET_TOOL if decision else None,
        additional_tool=_QUERY_TOOL if with_lookup else None,
        max_tokens=2_000 if with_lookup else 8,
    )
    monkeypatch.setattr(ae6b_lifecycle, "_pricing", _cny_pricing)
    # The run-level preflight must reject a later capped item before the earlier
    # uncapped item reaches the gateway.
    items = [_item(None), _item(cap, ordinal=1)] if mismatch else [_item(cap)]
    if mismatch == "approval_script":
        items[-1]["expected"]["approval_decisions"] = ["APPROVED"]
    if decision:
        items[-1]["expected"].update(
            approval_decisions=[decision], assertions={"ticket_count": int(decision == "APPROVED")}
        )
        if require_followup:
            items[-1]["expected"]["assertions"]["min_turns"] = 2
    if holdout:
        for item in items:
            item["split"] = "HOLDOUT"
    setup = await ae6b_lifecycle.create_interactive_driver_experiment(
        factory, items=items, split="HOLDOUT" if holdout else "DEV",
        purpose="RELEASE_GATE" if holdout else "DEVELOPMENT",
        sandbox_writes=sandbox_writes,
    )
    workspace = setup.run.workspace_id
    if decision:
        async with factory() as session, session.begin():
            email = f"{uuid4()}@example.test"
            approver = User(email=email, normalized_email=email, password_hash="test")
            session.add(approver)
            await session.flush()
            session.add(
                OrganizationMembership(
                    organization_id=setup.base["organization_id"], user_id=approver.id, role="ADMIN"
                )
            )
    if mismatch == "invalid_current_route":
        async with factory() as session, session.begin():
            current = await session.get(ProviderCredential, setup.base["credential"].id)
            current.base_url = "invalid-route"
    contract = {
        "workspace_id": str(workspace),
        "pricing_snapshot_id": str(setup.variant.pricing_snapshot_id),
        "pricing_snapshot_hash": setup.variant.pricing_snapshot_hash,
        "provider": ROUTE_PROVIDER,
        "model": ROUTE_MODEL,
        "base_url": "https://off-route.invalid/v1" if mismatch == "route" else ROUTE_BASE_URL,
        "currency": "CNY",
        "input_price_per_1m": "0.10",
        "output_price_per_1m": "0.20",
        "cached_input_price_per_1m": None,
        "review_reference": "Synthetic local fixture, no real provider tariff.",
        "valid_until": (
            datetime.now(UTC) + timedelta(days=-1 if mismatch == "expired" else 1)
        ).isoformat(),
        "billing_terms": "text_tokens_only_including_failed_requests_v1",
        "request_mode": "provider_default",
        "max_billable_input_tokens": 16_000 if with_lookup else MAX_INPUT,
        "max_billable_output_tokens": 2_000 if with_lookup else 8,
        "input_bound": "utf8_bytes_plus_attested_framing_v1",
        "tokens_per_utf8_byte": 1,
        "tokens_per_message": 4,
        "tokens_per_request": 8,
    }
    path = tmp_path / "synthetic-contract.json"
    if decision:
        contract.update(
            billing_terms="local_function_tokens_only_including_failed_requests_v1",
            input_bound="openai_function_json_bytes_plus_attested_framing_v1",
        )
    if attempt_limit is not None:
        contract["max_attempts_per_episode"] = attempt_limit
    contracts = [contract]
    if mismatch == "ambiguous":
        contracts.append({**contract, "review_reference": "Second synthetic contract"})
    path.write_text(json.dumps({"schema_version": 1, "contracts": contracts}), encoding="utf-8")
    settings = Settings(
        testing=True,
        evaluation_sandbox_workspace_ids={workspace},
        evaluation_case_budget_attestations_path=None if mismatch == "missing" else path,
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    return setup


class _Provider:
    hold = HOLD
    def __init__(self, factory, workspace, *, uncertain=False):
        self.factory = factory
        self.workspace = workspace
        self.uncertain = uncertain
        self.calls = 0

    async def _read_reservations(self):
        async with self.factory() as session:
            attempts = list(
                await session.scalars(
                    select(RunBudgetAttempt).where(RunBudgetAttempt.workspace_id == self.workspace)
                )
            )
            parent = await session.scalar(
                select(CaseBudgetAccount).where(CaseBudgetAccount.workspace_id == self.workspace)
            )
            return attempts, parent

    async def complete(self, profile, credential, request):
        self.calls += 1
        assert profile.model == ROUTE_MODEL and credential.base_url == ROUTE_BASE_URL
        attempts, parent = await self._read_reservations()
        assert len(attempts) == self.calls
        assert parent.reserved_amount == self.calls * self.hold
        assert all(
            attempt.status == "RESERVED" and attempt.reserved_amount == self.hold
            for attempt in attempts
        )
        if self.uncertain:
            raise TimeoutError()
        return ModelResponse(
            content="Please provide your customer reference.",
            provider=ROUTE_PROVIDER,
            model=ROUTE_MODEL,
            usage=ModelUsage(input_tokens=12, output_tokens=6, total_tokens=18, cached_tokens=0),
            cost_estimate=CostEstimate(Decimal("0.000000001"), "USD"),
        )


class _ApprovalProvider(_Provider):
    outside_ref: str | None = None
    with_lookup = False

    async def complete(self, profile, credential, request):
        response = await super().complete(profile, credential, request)
        tools = {"query_customer", "create_ticket"} if self.with_lookup else {"create_ticket"}
        assert {tool.name for tool in request.tools} == tools
        if self.calls == (3 if self.with_lookup else 2):
            assert any(message.role == "tool" for message in request.messages)
            return response
        async with self.factory() as session:
            episode = await session.scalar(
                select(InteractiveEpisode).where(InteractiveEpisode.workspace_id == self.workspace)
            )
        if self.with_lookup and self.calls == 1:
            return replace(response, content="", tool_calls=(
                ModelToolCall("query_customer", {"customer_ref": episode.customer_ref}, "query-1"),
            ))
        if self.with_lookup:
            assert any(message.role == "tool" for message in request.messages)
        return ModelResponse(
            content="An approval is required.",
            provider=response.provider,
            model=response.model,
            usage=response.usage,
            tool_calls=(
                ModelToolCall(
                    name="create_ticket",
                    arguments={
                        "customer_ref": self.outside_ref or episode.customer_ref,
                        "subject": "Synthetic repair",
                    },
                    provider_tool_call_id="call-synthetic-approval",
                ),
            ),
        )


def _install_provider(monkeypatch, provider):
    def gateway(session, *, settings, trace_sink):
        return SqlAlchemyModelGateway(session, adapter=provider, trace_sink=trace_sink)

    monkeypatch.setattr(worker, "_production_model_gateway", gateway)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "funded", "attempt_limit", "dispatched", "with_lookup"),
    [
        ("APPROVED", 3, 3, 3, True),
        ("DENIED", 3, 3, 3, True),
        ("APPROVED", 4, 3, 3, True),
        ("APPROVED", 1, None, 1, False),
        ("DENIED", 3, 2, 2, True),
    ],
)
async def test_budgeted_approval_resumes_under_the_same_case_hold(
    db_resources, monkeypatch, tmp_path, decision, funded, attempt_limit, dispatched, with_lookup,
):
    _, factory = db_resources
    hold = Decimal("0.002") if with_lookup else HOLD
    setup = await _worker_case(
        factory, monkeypatch, tmp_path, cap=str(hold * funded), decision=decision,
        attempt_limit=attempt_limit, with_lookup=with_lookup, require_followup=funded == 4,
        sandbox_writes=decision == "APPROVED",
    )
    provider = _ApprovalProvider(factory, setup.run.workspace_id)
    provider.hold = hold
    provider.with_lookup = with_lookup
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
    _install_provider(monkeypatch, provider)
    resume = AgentRunService.resume

    async def check_unbound_resume(service, context, *, run_id, approval_id, case_budget=None):
        assert case_budget is not None
        with pytest.raises(AgentHubError) as denied:
            await resume(service, context, run_id=run_id, approval_id=approval_id)
        assert denied.value.code == "RUN_BUDGET_BINDING_UNAVAILABLE"
        return await resume(
            service, context, run_id=run_id, approval_id=approval_id, case_budget=case_budget
        )

    monkeypatch.setattr(AgentRunService, "resume", check_unbound_resume)
    await worker._execute_experiment_run(setup.run.id)
    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        case = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == setup.run.id
            )
        )
        assert case.status == "SUCCEEDED", (case.failure_code, case.safe_failure_message)
        approval = (
            await session.scalars(
                select(Approval).where(Approval.workspace_id == setup.run.workspace_id)
            )
        ).one()
        assert approval.requested_by != approval.decided_by
        assert approval.decision_status == decision
        assert approval.execution_status == (
            "SUCCEEDED" if decision == "APPROVED" else "NOT_STARTED"
        ), (approval.failure_code, approval.safe_failure_message, case.observation["stop_reason"])
        assert case.observation["stop_reason"] == (
            "goal_met" if funded == dispatched == 3 else "budget_exhausted"
        )
        assert approval.execution_attempt_count == int(decision == "APPROVED")
        if decision == "APPROVED":
            policy_id = setup.run.execution_policy_version_id
            allowed_write = await session.scalar(
                select(EvaluationDispatchDecision.id)
                .join(
                    EvaluationRunBinding,
                    EvaluationRunBinding.id == EvaluationDispatchDecision.run_binding_id,
                )
                .join(
                    InteractiveEpisode,
                    InteractiveEpisode.instance_id == EvaluationRunBinding.environment_instance_id,
                )
                .where(
                    InteractiveEpisode.workspace_id == case.workspace_id,
                    InteractiveEpisode.case_id == case.id,
                    EvaluationRunBinding.workspace_id == case.workspace_id,
                    EvaluationRunBinding.agent_run_id == approval.run_id,
                    EvaluationRunBinding.case_result_id == case.id,
                    EvaluationRunBinding.policy_version_id == policy_id,
                    EvaluationDispatchDecision.policy_version_id == policy_id,
                    EvaluationDispatchDecision.mode == "SANDBOX",
                    EvaluationDispatchDecision.effect == "WRITE",
                    EvaluationDispatchDecision.decision == "ALLOW",
                )
            )
            assert allowed_write is not None
        parent = await session.get(CaseBudgetAccount, (case.workspace_id, case.id))
        assert parent.reserved_amount == hold * dispatched
        assert parent.limit_amount == hold * funded
    assert provider.calls == dispatched


@pytest.mark.asyncio
async def test_budgeted_script_cannot_approve_a_write_outside_its_fixture(
    db_resources, monkeypatch, tmp_path
):
    _, factory = db_resources
    setup = await _worker_case(factory, monkeypatch, tmp_path, cap="1.00", decision="APPROVED")
    provider = _ApprovalProvider(factory, setup.run.workspace_id)
    provider.outside_ref = f"other-test-fixture-{uuid4()}"
    async with factory() as session, session.begin():
        other = Customer(
            workspace_id=setup.run.workspace_id,
            customer_ref=provider.outside_ref,
            name="Different synthetic fixture",
            is_evaluation_fixture=True,
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
    _install_provider(monkeypatch, provider)
    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        case = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == setup.run.id
            )
        )
        assert "stop_reason" in case.observation, (case.failure_code, case.safe_failure_message)
        assert case.observation["stop_reason"] == "approval_outside_case_fixture"
        approval = await session.scalar(
            select(Approval).where(Approval.workspace_id == setup.run.workspace_id)
        )
        assert approval.decision_status != "APPROVED"
        assert approval.execution_attempt_count == 0
        assert await session.scalar(select(Ticket.id).where(Ticket.customer_id == other_id)) is None
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("turns_funded", [1, 2])
async def test_formal_worker_reserves_per_turn_and_blocks_unbudgeted_reentry(
    db_resources, monkeypatch, tmp_path, turns_funded
):
    _, factory = db_resources
    setup = await _worker_case(factory, monkeypatch, tmp_path, cap=str(HOLD * turns_funded))
    provider = _Provider(factory, setup.run.workspace_id)
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
    _install_provider(monkeypatch, provider)

    # Read committed holds in a separate session before the gateway starts the
    # provider timeout. Each serial dispatch must consume exactly one snapshot.
    snapshots = asyncio.Queue(maxsize=1)
    reserve = CaseBudgetAttemptAdapter.reserve_attempt
    read_reservations = provider._read_reservations

    async def reserve_and_observe(adapter, *args, **kwargs):
        hold = await reserve(adapter, *args, **kwargs)
        attempts, parent = await read_reservations()
        assert any(
            row.run_id == hold.run_id and row.attempt_identity == hold.attempt_identity
            for row in attempts
        )
        snapshots.put_nowait((attempts, parent))
        return hold

    async def consume_snapshot():
        return snapshots.get_nowait()

    monkeypatch.setattr(CaseBudgetAttemptAdapter, "reserve_attempt", reserve_and_observe)
    monkeypatch.setattr(provider, "_read_reservations", consume_snapshot)
    dispatch = InteractiveLifecycle.dispatch

    async def assert_other_executors_denied(lifecycle, identity, **kwargs):
        # This happens after preparation but before DISPATCH_INTENT. The child
        # account must already be visible, even to the generic Run worker.
        async with factory() as session:
            turn = await session.scalar(
                select(InteractiveEpisodeTurn).where(
                    InteractiveEpisodeTurn.workspace_id == identity.workspace_id,
                    InteractiveEpisodeTurn.case_id == identity.case_id,
                    InteractiveEpisodeTurn.turn_index == kwargs["turn_index"],
                )
            )
            run = await session.get(AgentRun, turn.agent_run_id)
            assert await session.get(RunBudgetAccount, (identity.workspace_id, run.id)) is not None
        with pytest.raises(AgentHubError, match="bound case budget") as blocked:
            await AgentRunService(factory, **run_policies()).execute_prepared_run(
                setup.context, run_id=run.id
            )
        assert blocked.value.code == "RUN_BUDGET_BINDING_UNAVAILABLE"
        with pytest.raises(AgentHubError) as rejected:
            await ThreadService(
                factory,
                run_service=AgentRunService(factory, **run_policies()),
                thread_protection=ThreadProtection(),
            ).submit_turn(
                setup.context,
                run.thread_id,
                user_input=run.input_text,
                client_token=turn.client_token,
            )
        assert rejected.value.code == "INTERACTIVE_CASE_EXECUTOR_REQUIRED"
        await dispatch(lifecycle, identity, **kwargs)

    monkeypatch.setattr(InteractiveLifecycle, "dispatch", assert_other_executors_denied)
    await worker._execute_experiment_run(setup.run.id)
    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        case = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == setup.run.id
            )
        )
        assert case.status == "SUCCEEDED", (case.failure_code, case.observation)
        assert case.observation["executed_turn_count"] == 2
        assert case.observation["stop_reason"] == (
            "budget_exhausted" if turns_funded == 1 else "goal_met"
        )
        parent = await session.get(CaseBudgetAccount, (case.workspace_id, case.id))
        assert parent.reserved_amount == parent.limit_amount == HOLD * turns_funded
        assert parent.settled_amount == 0
        bindings = list(
            await session.scalars(
                select(CaseBudgetRunBinding).where(CaseBudgetRunBinding.case_id == case.id)
            )
        )
        assert len(bindings) == 2
        children = list(
            await session.scalars(
                select(RunBudgetAccount).where(RunBudgetAccount.case_id == case.id)
            )
        )
        assert {row.agent_run_id for row in bindings} == {child.run_id for child in children}
        assert sum(child.reserved_amount for child in children) == parent.reserved_amount
        rows = list(
            await session.scalars(
                select(CaseBudgetResponseObservation).where(
                    CaseBudgetResponseObservation.case_id == case.id
                )
            )
        )
        assert len(rows) == provider.calls == turns_funded
        assert snapshots.empty()
        assert all(
            row.cost_currency == "USD" and row.cost_amount == Decimal("0.000000001") for row in rows
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mismatch", "reason"),
    [
        ("route", "BILLING_ROUTE_MISMATCH"),
        ("invalid_current_route", "BILLING_ROUTE_OR_PRICE_MISMATCH"),
        ("missing", "BILLING_PROOF_MISSING"),
        ("expired", "BILLING_PROOF_EXPIRED"),
        ("ambiguous", "BILLING_PROOF_AMBIGUOUS"),
        ("approval_script", "INTERACTIVE_CASE_BUDGET_APPROVAL_UNSUPPORTED"),
        ("first_quote_exceeds_cap", "BILLING_FIRST_QUOTE_EXCEEDS_CASE_LIMIT"),
    ],
)
async def test_all_plan_items_are_preflighted_before_any_dispatch(
    db_resources, monkeypatch, tmp_path, mismatch, reason
):
    _, factory = db_resources
    cap = "0.00000001" if mismatch == "first_quote_exceeds_cap" else "1.00"
    setup = await _worker_case(factory, monkeypatch, tmp_path, cap=cap, mismatch=mismatch)
    provider = _Provider(factory, setup.run.workspace_id)
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
    _install_provider(monkeypatch, provider)
    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        run = await session.get(EvaluationExperimentRun, setup.run.id)
        cases = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id
                )
            )
        )
        assert len(cases) == 2 and all(row.status == "FAILED" for row in cases)
        assert run.failure_code == "INTERACTIVE_COST_RESERVATION_UNAVAILABLE"
        assert all(row.failure_code == run.failure_code for row in cases)
        assert reason in run.safe_failure_message
        assert all(row.safe_failure_message == run.safe_failure_message for row in cases)
        assert not await session.scalar(
            select(InteractiveEpisode.case_id).where(
                InteractiveEpisode.workspace_id == run.workspace_id
            )
        )
    assert provider.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["after_commit", "timeout", "observation_write", "unknown_write"])
async def test_lost_fence_and_unknown_outcome_retain_budget_without_replay(
    db_resources, monkeypatch, tmp_path, loss
):
    _, factory = db_resources
    setup = await _worker_case(factory, monkeypatch, tmp_path, cap="1.00")
    provider = _Provider(
        factory, setup.run.workspace_id, uncertain=loss in {"timeout", "unknown_write"}
    )
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "d" * 40)
    _install_provider(monkeypatch, provider)
    if loss == "after_commit":
        reserve = RunBudgetAttemptAdapter.reserve_attempt

        async def expire_owner(adapter, *args, **kwargs):
            hold = await reserve(adapter, *args, **kwargs)
            async with factory() as session, session.begin():
                run = await session.get(AgentRun, hold.run_id)
                run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            return hold

        monkeypatch.setattr(RunBudgetAttemptAdapter, "reserve_attempt", expire_owner)
    elif loss in {"observation_write", "unknown_write"}:

        async def fail_evidence_write(*args, **kwargs):
            raise RuntimeError("simulated database failure after dispatch")

        method = (
            "record_response_observation" if loss == "observation_write" else "mark_unknown_outcome"
        )
        monkeypatch.setattr(CaseBudgetLedger, method, fail_evidence_write)
    await worker._execute_experiment_run(setup.run.id)
    await worker._execute_experiment_run(setup.run.id)
    async with factory() as session:
        case = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == setup.run.id
            )
        )
        turn = await session.scalar(
            select(InteractiveEpisodeTurn).where(InteractiveEpisodeTurn.case_id == case.id)
        )
        run = await session.get(AgentRun, case.agent_run_id)
        assert case.failure_code == "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED"
        assert run.status == "NEEDS_ATTENTION" and turn.dispatch_status == "UNKNOWN_OUTCOME"
        attempts = list(
            await session.scalars(
                select(RunBudgetAttempt).where(RunBudgetAttempt.case_id == case.id)
            )
        )
        assert len(attempts) == 1
        assert attempts[0].status == ("UNKNOWN_OUTCOME" if loss == "timeout" else "RESERVED")
        parent = await session.get(CaseBudgetAccount, (case.workspace_id, case.id))
        assert parent.reserved_amount == HOLD and parent.settled_amount == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CaseBudgetResponseObservation)
                .where(CaseBudgetResponseObservation.case_id == case.id)
            )
            == 0
        )
    assert provider.calls == (0 if loss == "after_commit" else 1)
