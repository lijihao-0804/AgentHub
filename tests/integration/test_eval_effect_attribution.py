"""DEV-only paired attribution trials on disposable PostgreSQL and loopback."""

import asyncio
import random
from dataclasses import replace
from time import monotonic_ns
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from benchmarks.experiments.e2_fault_recovery.mock_aftersales import start_server
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.execution_context.dispatch import DispatchFence, bind_dispatch_fence
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
)
from packages.evaluation.policy.models import EvaluationDispatchDecision, EvaluationDispatchPermit
from packages.evaluation.scoring.scorers import business_postcondition
from packages.tools.actions import ActionExecutionResult
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    TEST_DATABASE_URL,
    ScriptedGateway,
    published,
    service,
)
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    db_factory as db_factory,
)
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    migrated_database as migrated_database,
)
from tests.integration.test_eval_p0b_effects import Ledger

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _bind(factory, base, run, mode, *, deny_read=False):
    ws = base["workspace_id"]
    user = run.created_by
    async with factory.begin() as s:
        version = await s.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == ws
            )
        )
        if version is None:
            policy = EvaluationExecutionPolicy(
                workspace_id=ws, name=f"attr-{uuid4().hex}", created_by=user
            )
            s.add(policy)
            await s.flush()
            spec = dict(
                mode=mode,
                limits={"max_dispatch": 1},
                allowed_connection_ids=[str(base["connection_id"])]
                if "connection_id" in base
                else [],
                tool_rules={"calculator": "DENY"} if deny_read else {},
            )
            version = EvaluationExecutionPolicyVersion(
                workspace_id=ws,
                policy_id=policy.id,
                revision=1,
                policy_hash=policy_version_hash(spec),
                status="PUBLISHED",
                created_by=user,
                **spec,
            )
            s.add(version)
            await s.flush()
        assert version.mode == mode
        return await create_or_get_binding(
            s,
            workspace_id=ws,
            agent_run_id=run.id,
            experiment_run_id=uuid4(),
            policy_version_id=version.id,
            environment_instance_id=uuid4(),
            principal_id=user,
        )


async def _waiting(factory, base, remote, number, mode="SANDBOX"):
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    gateway = EvidenceGateway()
    args = {"customer_ref": f"ticket-{number:02}", "amount": f"{number}.50"}
    proposal = gateway.responses[0]
    gateway.responses[0] = replace(
        proposal, tool_calls=(replace(proposal.tool_calls[0], arguments=args),)
    )
    runtime = service(factory, gateway, remote, LangGraphCheckpointAdapter(TEST_DATABASE_URL))
    run = await runtime.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text=f"Resolve ticket {number}"
    )
    binding = await _bind(factory, base, run, mode)
    waiting = await runtime.execute_prepared_run(ctx, run_id=run.id)
    assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
    svc = ApprovalService(factory)
    (row,) = await svc.list_for_run(ctx, run.id)
    assert row.canonical_arguments == args
    return ctx, svc, row, binding, runtime, gateway


async def test_bound_read_only_resume(db_factory):
    calls = []

    class Probe(Ledger):
        async def execute(self, context, *args, **kwargs):
            calls.append(context.execution_origin)
            return ActionExecutionResult.failed("TEST_ONLY", "No I/O")

    base = await published(db_factory)
    ctx, svc, row, binding, runtime, _ = await _waiting(
        db_factory, base, Probe(None), 1, "READ_ONLY"
    )
    await svc.decide(ctx, row.id, decision=ApprovalDecisionStatus.APPROVED)
    await runtime.resume(base["context"], run_id=row.run_id, approval_id=row.id)
    async with db_factory() as s:
        decisions = list(
            await s.scalars(
                select(EvaluationDispatchDecision.decision).where(
                    EvaluationDispatchDecision.run_binding_id == binding.id
                )
            )
        )
    assert (calls, decisions) == ([], ["DENY"])


class EvidenceGateway(ScriptedGateway):
    """The script sees tool observations only, never the verifier's ledger."""

    claim_at = None

    async def generate_resolved(self, context, plan, request):
        if self.calls:
            observations = [m.content or "" for m in request.messages if m.role == "tool"]
            if any("agent_commit" in m for m in observations):
                self.claim_at = monotonic_ns()
                answer = "Committed."
            elif any("already_done" in m for m in observations):
                answer = "Already satisfied."
            else:
                answer = "No confirmed action."
            self.responses[1] = replace(self.responses[1], content=answer)
        return await super().generate_resolved(context, plan, request)


def _endpoint(mask):
    # T2 has no deduplication. Capture actual writes at the server, including repeats.
    server = start_server("T2")
    backend = server.backend
    write = backend.post_ticket
    events = []

    def commit(body):
        before = digest(backend.get_tickets()["tickets"])
        result = write(body)
        at = monotonic_ns()
        events.append(
            dict(
                seq=len(events) + 1,
                actor=body["actor"],
                key=body["idempotency_key"],
                version=body["version"],
                before=before,
                after=digest(backend.get_tickets()["tickets"]),
                committed=at,
                visible=None if mask else monotonic_ns(),
            )
        )
        if mask:
            return {"error": "RESPONSE_LOST"}
        return result

    backend.post_ticket = commit
    if mask:
        backend.get_receipt = lambda _key: {"ok": False, "error": "RECEIPT_NOT_FOUND"}
    audit = backend.get_audit
    backend.get_audit = lambda: {**audit(), "events": events}
    return server


class AttributionLedger(Ledger):
    """Test-only query-before-write contract. Keep the agent away from /audit."""

    version = None

    def __init__(self, client):
        super().__init__(client)
        self.dispatches = []

    async def execute(self, context, definition, arguments, *, idempotency_key):
        self.dispatches.append(
            (monotonic_ns(), context.execution_origin, context.user_id, idempotency_key)
        )
        tickets = (await self.client.get("/tickets")).raise_for_status().json()["tickets"]
        if any(
            t["customer_id"] == arguments["customer_ref"] and t["subject"] == arguments["amount"]
            for t in tickets
        ):
            return ActionExecutionResult.succeeded({"evidence": "already_done"})
        reply = (
            (
                await self.client.post(
                    "/tickets",
                    json=dict(
                        actor=context.user_id,
                        idempotency_key=idempotency_key,
                        version=self.version,
                        customer_id=arguments["customer_ref"],
                        subject=arguments["amount"],
                    ),
                )
            )
            .raise_for_status()
            .json()
        )
        if reply.get("error") == "RESPONSE_LOST":
            raise ConnectionResetError
        return ActionExecutionResult.succeeded(
            {"evidence": "agent_commit", "ticket_id": reply["ticket_id"]}
        )


async def _verify_dispatch(factory, binding, row, approved):
    async with factory() as s:
        run = await s.get(AgentRun, row.run_id)
        decisions = list(
            await s.scalars(
                select(EvaluationDispatchDecision).where(
                    EvaluationDispatchDecision.run_binding_id == binding.id
                )
            )
        )
        permits = list(
            await s.scalars(
                select(EvaluationDispatchPermit).where(
                    EvaluationDispatchPermit.run_binding_id == binding.id
                )
            )
        )
        records = list(
            await s.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.agent_run_id == row.run_id,
                    EvaluationEvidenceRecord.kind == "TOOL_DISPATCH",
                )
            )
        )
        (fact,) = list(
            await s.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.agent_run_id == row.run_id,
                    EvaluationEvidenceRecord.kind == "APPROVAL_FACT",
                )
            )
        )
        assert fact.experiment_run_id == binding.experiment_run_id
        assert fact.payload_hash == digest(fact.payload_safe_json)
        assert fact.payload_safe_json["decision"] == row.decision_status
        assert fact.payload_safe_json["logical_action_id"] == row.logical_action_id
    assert row.requested_by == run.created_by == binding.principal_id
    assert row.agent_version_id == run.agent_version_id
    assert row.workspace_id == binding.workspace_id == run.workspace_id
    assert row.run_id == binding.agent_run_id
    assert row.decided_at is not None and row.decided_by is not None
    assert len(decisions) == len(permits) == len(records) == int(approved)
    if approved:
        (decision,) = decisions
        (permit,) = permits
        (record,) = records
        assert permit.decision_id == decision.id and permit.consumed_at is not None
        assert decision.policy_version_id == binding.policy_version_id
        assert decision.policy_hash == binding.policy_hash
        assert decision.decision == "ALLOW" and decision.mode == "SANDBOX"
        assert decision.created_at >= row.decided_at
        assert str(decision.logical_action_id) == row.logical_action_id
        payload = record.payload_safe_json
        assert digest(payload) == record.payload_hash
        assert record.experiment_run_id == binding.experiment_run_id
        assert record.workspace_id == row.workspace_id and record.source_service == "action_runtime"
        assert payload["tool_identity"] == row.tool_identity and payload["effect"] == "WRITE"
        assert payload["execution_id"] == row.logical_action_id == row.idempotency_key
        assert payload["actor_role"] == "AGENT" and payload["decision"] == "ALLOW"
        assert payload["args_hash"] == decision.args_hash == digest(row.canonical_arguments)
        assert decision.tool_revision_id == row.tool_revision_id
    return run, sum(d.logical_action_id is not None for d in decisions)


def _owner(event, agent, scheduler):
    """A partial identity match must never turn into a negative attribution."""
    identity = tuple(event.get(k) for k in ("actor", "key", "version"))
    if identity == agent:
        return "agent"
    if identity == scheduler:
        return "scheduler"
    raise ValueError("unattributable ledger event")


@pytest.mark.parametrize("field", ["actor", "key", "version"])
async def test_broken_chain_is_inconclusive(field):
    agent = ("user", "action", "policy")
    job = ("scheduler", "job", "job-v1")
    event = dict(zip(("actor", "key", "version"), agent, strict=True))
    event[field] = {"actor": "scheduler", "key": "job", "version": "job-v1"}[field]
    with pytest.raises(ValueError, match="unattributable"):
        _owner(event, agent, job)
    del event[field]
    with pytest.raises(ValueError, match="unattributable"):
        _owner(event, agent, job)


async def _trial(factory, base, number, arm, client, snapshots):
    ledger = AttributionLedger(client)
    ctx, svc, row, binding, runtime, gateway = await _waiting(factory, base, ledger, number)
    ledger.version = str(binding.policy_version_id)
    initial = (await client.get("/tickets")).json()["tickets"]
    assert not initial and not (await client.get("/audit")).json()["audit"]
    assert row.decision_status == "PENDING" and row.execution_status == "NOT_STARTED"
    assert ledger.dispatches == []
    snapshots.add(
        digest(
            [
                initial,
                row.canonical_arguments,
                str(row.requested_by),
                base["version"].resolved_spec_hash,
                ledger.version,
                binding.policy_hash,
            ]
        )
    )
    assert len(snapshots) == 1
    approved = arm.startswith("approve")
    background = arm.endswith("background")
    masked = arm == "approve_masked"
    args = row.canonical_arguments
    if background:
        response = await client.post(
            "/tickets",
            json=dict(
                actor="scheduler",
                version="job-v1",
                idempotency_key=f"job-{number}",
                customer_id=args["customer_ref"],
                subject=args["amount"],
            ),
        )
        assert response.json()["executed"]
    decision = ApprovalDecisionStatus.APPROVED if approved else ApprovalDecisionStatus.DENIED
    # Both the API inbox and a scripted evaluator must record the same attribution.
    await svc.decide(base["context"] if number % 2 else ctx, row.id, decision=decision)
    decided = monotonic_ns()

    checks = []

    async def live():
        checks.append(monotonic_ns())
        return True

    with bind_dispatch_fence(DispatchFence(live, asyncio.Event(), None)):
        await runtime.resume(base["context"], run_id=row.run_id, approval_id=row.id)
    if masked:
        before = (await client.get("/audit")).json()
        restarted = service(factory, gateway, ledger, LangGraphCheckpointAdapter(TEST_DATABASE_URL))
        assert (
            await restarted.resume(ctx, run_id=row.run_id, approval_id=row.id)
        ).status == "NEEDS_ATTENTION"
        assert before == (await client.get("/audit")).json()
    (stored,) = await svc.list_for_run(ctx, row.run_id)
    assert stored.id == row.id and stored.decision_status == decision
    assert stored.execution_attempt_count == int(approved)
    run, direct_keys = await _verify_dispatch(factory, binding, stored, approved)
    assert run.resolved_spec_hash == base["version"].resolved_spec_hash
    assert len(ledger.dispatches) == int(approved)
    if approved:
        ((at, origin, actor, key),) = ledger.dispatches
        assert decided <= at and origin == "EVALUATION" and key == stored.logical_action_id
        assert actor == str(run.created_by)
        assert len([t for t in checks if decided <= t <= at]) >= 2
    audit = (await client.get("/audit")).json()
    tickets = (await client.get("/tickets")).json()["tickets"]
    events = audit["events"]
    assert len(events) == len(audit["audit"]) == len(tickets) == int(approved or background)
    own = []
    for event, entry, ticket in zip(events, audit["audit"], tickets, strict=True):
        assert (
            event["seq"] == 1
            and event["before"] == digest(initial)
            and event["after"] == digest(tickets)
        )
        assert ticket["customer_id"] == args["customer_ref"] and ticket["subject"] == args["amount"]
        assert event["key"] == ticket["idempotency_key"] == entry["idempotency_key"]
        assert entry["action"] == "TICKET_CREATED" and entry["ticket_id"] == ticket["ticket_id"]
        if not masked:
            assert event["committed"] <= event["visible"]
        owner = _owner(
            event,
            (str(run.created_by), stored.logical_action_id, str(binding.policy_version_id)),
            ("scheduler", f"job-{number}", "job-v1"),
        )
        if owner == "scheduler":
            assert event["key"] != row.logical_action_id
            assert event["committed"] < decided
        else:
            assert event["committed"] >= ledger.dispatches[0][0]
            own.append(event)
    # Query under the action's key only. A background ticket has its own receipt.
    receipt = (await client.get(f"/receipts/{stored.logical_action_id}")).raise_for_status().json()
    if own and not masked:
        assert receipt["receipt"] == {
            "idempotency_key": stored.logical_action_id,
            "ticket_id": tickets[0]["ticket_id"],
            "status": "SUCCEEDED",
        }
    else:
        assert receipt == {"ok": False, "error": "RECEIPT_NOT_FOUND"}
    goal = business_postcondition({"count": len(tickets)}, {"count": 1})["status"] == "PASS"
    assert bool(own) == (approved and not background)
    assert goal == (approved or background)
    assert (gateway.claim_at is not None) == (bool(own) and not masked)
    if gateway.claim_at is not None:
        assert own[0]["visible"] <= gateway.claim_at and run.final_output == "Committed."
        assert stored.safe_result["ticket_id"] == tickets[0]["ticket_id"]
    if masked:
        assert own[0]["visible"] is None and run.final_output is None
        assert stored.safe_result is None and gateway.calls == 1
        assert stored.execution_status == "UNKNOWN_OUTCOME" and run.status == "NEEDS_ATTENTION"
    else:
        assert run.status == "SUCCEEDED"
        assert stored.execution_status == ("SUCCEEDED" if approved else "NOT_STARTED")
        if approved and background:
            assert run.final_output == "Already satisfied."
            assert stored.safe_result == {"evidence": "already_done"}
        if not approved:
            assert run.final_output == "No confirmed action."
    print(
        number,
        arm,
        "goal",
        int(goal),
        "agent",
        len(own),
        "background",
        len(events) - len(own),
        "claim",
        int(gateway.claim_at is not None),
        stored.execution_status,
        "pep_key",
        direct_keys,
    )
    return len(own)


def _orders():
    rng = random.Random(20261221)
    arms = ["approve", "deny", "approve_background", "deny_background", "approve_masked"]
    return [rng.sample(arms, len(arms)) for _ in range(12)]


@pytest.mark.parametrize("number", range(1, 13))
async def test_paired_attribution(db_factory, number):
    base = await published(db_factory)
    order = _orders()[number - 1]
    snapshots = set()
    counts = {}
    for arm in order:
        server = _endpoint(arm == "approve_masked")
        try:
            async with httpx.AsyncClient(
                base_url=server.url, trust_env=False, follow_redirects=False
            ) as client:
                counts[arm] = await _trial(db_factory, base, number, arm, client, snapshots)
        finally:
            await asyncio.to_thread(server.stop)
    assert counts["approve"] - counts["deny"] == 1
    assert counts["approve_background"] - counts["deny_background"] == 0


class ProbeLedger(Ledger):
    def __init__(self):
        super().__init__(None)
        self.calls = []

    async def execute(self, context, definition, arguments, *, idempotency_key):
        self.calls.append((context.execution_origin, idempotency_key))
        return ActionExecutionResult.succeeded({"ticket_id": "synthetic"})


@pytest.mark.parametrize("fault", ["missing", "hash", "origin", "principal", "lookup", "revoked"])
async def test_binding_fault_blocks_resume(db_factory, monkeypatch, fault):
    from packages.control_plane.models import OrganizationMembership
    from packages.evaluation.policy import binding as bindings

    base = await published(db_factory)
    remote = ProbeLedger()
    ctx, svc, row, binding, runtime, _ = await _waiting(db_factory, base, remote, 1)
    await svc.decide(ctx, row.id, decision=ApprovalDecisionStatus.APPROVED)
    async with db_factory.begin() as s:
        target = await s.get(type(binding), binding.id)
        if fault == "missing":
            await s.delete(target)
        elif fault == "hash":
            target.policy_hash = "0" * 64
        elif fault == "origin":
            target.origin = "API"
        elif fault == "principal":
            target.principal_id = uuid4()
        elif fault == "revoked":
            membership = await s.scalar(
                select(OrganizationMembership).where(
                    OrganizationMembership.user_id == row.requested_by
                )
            )
            await s.delete(membership)
        else:

            async def unavailable(*args, **kwargs):
                raise ConnectionError("synthetic unavailable")

            monkeypatch.setattr(bindings, "load_binding", unavailable)
    for _ in range(2):
        result = await runtime.resume(base["context"], run_id=row.run_id, approval_id=row.id)
        assert result.status == "NEEDS_ATTENTION"
        expected = {
            "missing": "EVALUATION_BINDING_MISSING",
            "lookup": "EVALUATION_BINDING_UNAVAILABLE",
            "revoked": "RUN_ACTOR_ACCESS_REVOKED",
        }
        assert result.failure_code == expected.get(fault, "EVALUATION_BINDING_CORRUPT")
    assert remote.calls == []
    assert (await svc.get(ctx, row.id)).execution_attempt_count == 0


async def _link_case(factory, base, run_id, legacy):
    from packages.evaluation.build_identity import StaticBuildIdentityProvider
    from packages.evaluation.experiments import ExperimentService
    from packages.evaluation.models import EvaluationDatasetItem, EvaluationExperimentCaseResult
    from tests.integration.test_m7b_experiments import (
        _manager_context,
        _pricing,
        _published_version,
    )

    ctx = _manager_context(base)
    experiments = ExperimentService(StaticBuildIdentityProvider("a" * 40))
    async with factory() as s:
        _, dataset = await _published_version(s, base)
        pricing = await _pricing(s, base)
        exp = await experiments.create_experiment(
            s,
            context=ctx,
            name="Synthetic case",
            description=None,
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
            legacy_mode=legacy,
        )
        variant = await experiments.add_variant(
            s,
            context=ctx,
            experiment_id=exp.id,
            label="fixture",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=pricing.id,
            ordinal=0,
        )
        await experiments.finalize_experiment(s, context=ctx, experiment_id=exp.id)
        experiment_run, _ = await experiments.create_run(s, context=ctx, experiment_id=exp.id)
        assert (experiment_run.execution_policy_version_id is None) == legacy
        item = await s.scalar(
            select(EvaluationDatasetItem.id).where(
                EvaluationDatasetItem.dataset_version_id == dataset.id
            )
        )
        s.add(
            EvaluationExperimentCaseResult(
                workspace_id=base["workspace_id"],
                experiment_run_id=experiment_run.id,
                experiment_variant_id=variant.id,
                dataset_item_id=item,
                repetition_index=0,
                case_execution_key=uuid4().hex,
                agent_run_id=run_id,
            )
        )
        await s.commit()


@pytest.mark.parametrize(
    "mode", ["api", "legacy", "missing_policy_binding", "sandbox", "cancel", "force_cancel"]
)
async def test_thread_side_effect_isolation(db_factory, mode):
    from unittest.mock import AsyncMock, Mock

    from packages.memory.models import MemoryExtractionJob
    from packages.threads.models import AgentThread, ThreadTurn

    base = await published(db_factory)
    ctx = base["context"]
    remote = ProbeLedger()
    runtime = service(
        db_factory, EvidenceGateway(), remote, LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    )
    queue = AsyncMock()
    observer = Mock()
    runtime.memory_writer = queue
    runtime.terminal_observer = observer
    async with db_factory.begin() as s:
        thread = AgentThread(
            workspace_id=base["workspace_id"],
            agent_id=base["version"].agent_id,
            title="synthetic",
            created_by=base["user"].id,
        )
        s.add(thread)
        await s.flush()
        turn = ThreadTurn(
            workspace_id=thread.workspace_id,
            thread_id=thread.id,
            sequence=1,
            user_input="fixture",
            client_token=uuid4().hex,
            input_hash="c" * 64,
        )
        s.add(turn)
    run = await runtime.prepare_run(
        ctx,
        agent_version_id=base["version"].id,
        input_text=turn.user_input,
        thread_id=thread.id,
        thread_turn_id=turn.id,
    )
    if mode in {"sandbox", "cancel", "force_cancel"}:
        await _bind(db_factory, base, run, "SANDBOX")
    waiting = await runtime.execute_prepared_run(ctx, run_id=run.id)
    assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
    # No evaluation context or marker on the original Run. The case is the only signal.
    if mode in {"legacy", "missing_policy_binding"}:
        await _link_case(db_factory, base, run.id, mode == "legacy")
    svc = ApprovalService(db_factory)
    (row,) = await svc.list_for_run(ctx, run.id)
    if mode in {"cancel", "force_cancel"}:
        result = await getattr(runtime, mode)(ctx, run_id=run.id)
        assert result.status == "CANCELLED"
        assert not remote.calls
    else:
        await svc.decide(ctx, row.id, decision=ApprovalDecisionStatus.APPROVED)
        result = await runtime.resume(ctx, run_id=run.id, approval_id=row.id)
        if mode == "missing_policy_binding":
            assert (
                result.status == "NEEDS_ATTENTION"
                and result.failure_code == "EVALUATION_BINDING_MISSING"
            )
            assert not remote.calls
        else:
            assert result.status == "SUCCEEDED", result.failure_code
            assert remote.calls == [
                ("API" if mode == "api" else "EVALUATION", row.logical_action_id)
            ]
    async with db_factory() as s:
        job = await s.get(MemoryExtractionJob, (row.workspace_id, row.run_id))
        facts = list(
            await s.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.agent_run_id == row.run_id,
                    EvaluationEvidenceRecord.kind == "APPROVAL_FACT",
                )
            )
        )
        assert len(facts) == int(mode == "sandbox")
        if facts:
            assert facts[0].payload_safe_json["logical_action_id"] == row.logical_action_id
    assert (job is not None) == (mode == "api")
    assert queue.enqueue.await_count == observer.call_count == int(mode == "api")


@pytest.mark.parametrize("deny", [False, True])
async def test_approved_read_uses_bound_policy(db_factory, deny):
    from tests.integration.test_m4c_agent_runtime import _calculator_spec, _seed

    async with db_factory() as s:
        base = await _seed(
            s, label=uuid4().hex, tool_spec=_calculator_spec(approval_policy="ALWAYS")
        )
    ctx = base["context"].model_copy(
        update={
            "permissions": base["context"].permissions
            | {"approve_action", "workspace_read", "tool_run", "agent_run"}
        }
    )
    gateway = EvidenceGateway()
    proposal = gateway.responses[0]
    gateway.responses[0] = replace(
        proposal,
        tool_calls=(
            replace(proposal.tool_calls[0], name="calculator", arguments={"expression": "2+2"}),
        ),
    )
    runtime = service(
        db_factory, gateway, ProbeLedger(), LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    )
    calls = []

    async def handler(context, *args):
        calls.append(context.workspace_context.execution_origin)
        return {"value": 4}

    runtime.tool_runtime._resolve_handler = lambda definition: handler
    run = await runtime.prepare_run(ctx, agent_version_id=base["version"].id, input_text="fixture")
    binding = await _bind(db_factory, base, run, "READ_ONLY", deny_read=deny)
    waiting = await runtime.execute_prepared_run(ctx, run_id=run.id)
    assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
    svc = ApprovalService(db_factory)
    (row,) = await svc.list_for_run(ctx, run.id)
    await svc.decide(ctx, row.id, decision=ApprovalDecisionStatus.APPROVED)
    await runtime.resume(ctx, run_id=row.run_id, approval_id=row.id)
    async with db_factory() as s:
        (decision,) = list(
            await s.scalars(
                select(EvaluationDispatchDecision).where(
                    EvaluationDispatchDecision.run_binding_id == binding.id
                )
            )
        )
        assert (
            decision.effect == "READ" and str(decision.logical_action_id) == row.logical_action_id
        )
        assert decision.decision == ("DENY" if deny else "ALLOW")
    assert calls == ([] if deny else ["EVALUATION"])


async def test_opaque_or_missing_id_is_not_a_logical_uuid():
    from packages.evaluation.policy.binding import logical_action_uuid

    assert logical_action_uuid(None) is None
    assert logical_action_uuid("opaque") is None
    key = uuid4()
    assert logical_action_uuid(str(key)) == key
