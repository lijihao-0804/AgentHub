"""Compose the real AgentHub interactive runtime with E3's isolated business fixture."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from traceback import format_exc
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e3_support_optimization.business_snapshot_capture import (
    capture_oracle_projection,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    score_formal_e0_case,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    ApprovalContractError,
    E3SupportFixtureStore,
    OrderOwnershipError,
)
from packages.agent_runtime.models import AgentRun, RunStep
from packages.approvals.models import Approval
from packages.evaluation.drivers import PreparedCaseExecution
from packages.evaluation.environment import StateAssertion, SupportFixtureEnvironment
from packages.evaluation.evidence.collector import record_environment_fact
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.models import InteractiveEpisodeTurn
from packages.evaluation.policy.binding import create_or_get_binding
from packages.evaluation.scenario_driver import ScriptedScenarioDriver
from packages.support.order_ownership import OrderOwnershipGuard
from packages.support.structured_state import StructuredSupportState
from packages.support.write_guard import SUPPORT_WRITE_GUARD_VERSION, SupportWriteGuard
from packages.tools.actions import ActionExecutionResult, ActionRegistry, ActionRuntime
from packages.tools.errors import ToolHandlerError
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime


class _FixtureEnvironment(SupportFixtureEnvironment):
    def __init__(
        self, db, *, store, customer_ref, workspace_id, give_reference, case_identity=None
    ):
        super().__init__(db, workspace_id=workspace_id, case_identity=case_identity)
        self.store = store
        self.source_customer_ref = customer_ref
        self.give_reference = give_reference

    def for_case(self, identity):
        return type(self)(
            self.session_factory,
            store=self.store,
            customer_ref=self.source_customer_ref,
            workspace_id=self.workspace_id,
            give_reference=self.give_reference,
            case_identity=identity,
        )

    def customer_ref(self, handle):
        self._require_handle(handle)
        return self.source_customer_ref

    async def assert_state(self, handle, assertions):
        self._require_handle(handle)
        await self._lifecycle.ensure_current(self._case_identity)
        state = self.store.snapshot()
        customer = next(
            row for row in state["customers"] if row["customer_ref"] == self.source_customer_ref
        )
        tickets = [row for row in state["tickets"] if row["customer_id"] == customer["customer_id"]]
        statuses = [row["status"] for row in tickets]
        expected = assertions.get("ticket_count")
        needs_reference = self.give_reference and await self._asked_for_reference(assertions)
        passed = not needs_reference and (expected is None or expected == len(tickets))
        return StateAssertion(
            passed,
            {"ticket_count": len(tickets), "ticket_statuses": statuses},
            "customer_ref_requested" if needs_reference else (None if passed else "ticket_count"),
        )

    async def _asked_for_reference(self, assertions):
        if assertions.get("turn_count") != 1:
            return False
        async with self.session_factory() as session:
            reply = await session.scalar(
                select(AgentRun.final_output)
                .join(InteractiveEpisodeTurn, InteractiveEpisodeTurn.agent_run_id == AgentRun.id)
                .where(
                    AgentRun.workspace_id == UUID(self.workspace_id),
                    InteractiveEpisodeTurn.case_id == self._case_identity.case_id,
                    InteractiveEpisodeTurn.turn_index == 0,
                )
            )
        request_pattern = r"(?:请|需要|告知|提供|告诉)[^。！？\n]{0,30}客户(?:编)?号"
        return bool(re.search(request_pattern, reply or ""))


class _ApprovedFixtureAction:
    def __init__(self, db, store, workspace_id, customer_ref):
        self.db = db
        self.store = store
        self.workspace_id = workspace_id
        self.customer_ref = customer_ref

    async def execute(self, context, definition, arguments, *, idempotency_key):
        if (
            context.workspace_id != self.workspace_id
            or arguments.get("customer_ref") != self.customer_ref
        ):
            return ActionExecutionResult.failed(
                "E3_CUSTOMER_SCOPE", "Customer is outside this case."
            )
        async with self.db() as session:
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == UUID(self.workspace_id),
                    Approval.idempotency_key == idempotency_key,
                )
            )
        if (
            approval is None
            or approval.tool_identity != definition.identity
            or approval.decision_status != "APPROVED"
            or approval.execution_status != "CLAIMED"
            or approval.decided_at is None
            or approval.canonical_arguments != arguments
        ):
            return ActionExecutionResult.failed(
                "E3_APPROVAL_REQUIRED", "No matching approved action."
            )
        try:
            _mirror_approval(self.store, approval)
            ticket = self.store.create_ticket_after_approval(
                approval_id=str(approval.id), **arguments
            )
        except (ApprovalContractError, OrderOwnershipError, TypeError):
            return ActionExecutionResult.failed(
                "E3_ACTION_INVALID", "Ticket action failed validation."
            )
        return ActionExecutionResult.succeeded(ticket)


class _FixtureToolRegistry(ToolRegistry):
    """Expose E3's read-only ticket projection only in the isolated runtime."""

    def __init__(self, query_customer, query_tickets):
        super().__init__(handler_overrides={"query_customer": query_customer})
        self._query_tickets = query_tickets

    def resolve(self, identity):
        if identity == "query_tickets":
            return self._query_tickets
        return super().resolve(identity)


def _mirror_approval(store, approval):
    store.record_approval(
        approval_id=str(approval.id),
        run_id=str(approval.run_id),
        decision_status=approval.decision_status,
        tool_identity=approval.tool_identity,
        canonical_arguments=approval.canonical_arguments,
        canonical_args_hash=approval.canonical_args_hash,
        decided_at=(approval.decided_at or approval.created_at).isoformat(),
    )


class _SandboxScenario(ScriptedScenarioDriver):
    async def _bind(
        self,
        context,
        agent_run_id,
        policy_version_id,
        experiment_run_id,
        *,
        case_result_id=None,
        lease_fence=None,
    ):
        if case_result_id is None or policy_version_id is None or experiment_run_id is None:
            raise RuntimeError("E3 requires a case-bound sandbox execution policy.")
        workspace_id = UUID(context.workspace_id)
        async with self.runtime.session_factory() as session:
            await create_or_get_binding(
                session,
                workspace_id=workspace_id,
                experiment_run_id=experiment_run_id,
                agent_run_id=agent_run_id,
                policy_version_id=policy_version_id,
                case_result_id=case_result_id,
                environment_instance_id=case_result_id,
                lease_fence=lease_fence,
            )
            await record_environment_fact(
                session,
                workspace_id=workspace_id,
                agent_run_id=agent_run_id,
                source_service="e3_order_fixture",
            )
            await session.commit()


class E3PlatformDriver:
    """Use platform approvals, checkpointing and Run evidence, with per-case order state."""

    def __init__(
        self,
        db,
        *,
        cases,
        evidence_dir: Path,
        runtime_factory,
        context_factory,
        approval_context_factory,
        retain_debug: bool = False,
        structured_support: bool = False,
        delayed_confirmation: bool = False,
    ):
        self.db = db
        self.cases = cases
        self.evidence_dir = evidence_dir.resolve()
        self.runtime_factory = runtime_factory
        self.context_factory = context_factory
        self.approval_context_factory = approval_context_factory
        self.retain_debug = retain_debug
        self.structured_support = structured_support
        self.delayed_confirmation = delayed_confirmation
        if delayed_confirmation and not structured_support:
            raise ValueError("delayed confirmation requires structured support and ownership")

    async def prepare(self, *, run, variant, item, case_identity):
        raw = self.cases[item.case_key]
        initial = raw["initial_state"]
        principal = initial["customers"][0]
        reference = principal["customer_ref"]
        workspace_id = str(run.workspace_id)
        directory = self.evidence_dir / str(case_identity.case_id)
        saved = directory / "before.json"
        if saved.exists():
            store = E3SupportFixtureStore.reopen(directory)
            before = json.loads(saved.read_text(encoding="utf-8"))
        else:
            store = E3SupportFixtureStore.create(directory)
            store.seed_fixture(
                customers=initial["customers"], orders=initial["orders"], tickets=initial["tickets"]
            )
            before = store.snapshot()
            with saved.open("x", encoding="utf-8") as stream:
                json.dump(before, stream, ensure_ascii=False)

        def customer_scope(context, arguments):
            if context.workspace_id != workspace_id or arguments.get("customer_ref") != reference:
                raise ToolHandlerError("CUSTOMER_NOT_FOUND", "The customer was not found.")
            return store.read_customer_scope(customer_ref=reference)

        async def query_customer(context, _definition, arguments, _db):
            state = customer_scope(context, arguments)
            return {
                "customer_ref": reference,
                "orders": state["orders"],
                "tickets": ticket_rows(state["tickets"]),
            }

        def ticket_rows(rows):
            if not self.delayed_confirmation:
                return rows
            return [dict(row, issue_summary=row.get("subject")) for row in rows]

        async def query_tickets(context, _definition, arguments, _db):
            return {"tickets": ticket_rows(customer_scope(context, arguments)["tickets"])}

        tools = ToolRuntime(
            session_factory=self.db,
            registry=_FixtureToolRegistry(query_customer, query_tickets),
        )
        actions = ActionRuntime(
            session_factory=self.db,
            registry=ActionRegistry(
                session_factory=self.db,
                overrides={
                    "create_ticket": _ApprovedFixtureAction(self.db, store, workspace_id, reference)
                },
            ),
        )
        support_options = {}
        support_state = None
        if self.structured_support:
            support_state = StructuredSupportState.open(
                directory / "structured-support-state.json",
                case_id=str(case_identity.case_id),
                workspace_id=workspace_id,
                write_confirmation=self.delayed_confirmation,
            )

            def current_binding(guard_context):
                if guard_context.workspace_id != workspace_id:
                    return None
                return store.read_customer_scope(customer_ref=reference)

            # The isolated environment binds the authorized principal independently of
            # model tool arguments. Read only rows in that principal's customer scope.
            verified = store.read_customer_scope(customer_ref=reference)
            support_state.bind_verified_customer(verified["customer"], verified["orders"])
            support_state.observe_authoritative_tickets(verified["tickets"])
            guard = OrderOwnershipGuard(state=support_state, binding_provider=current_binding)
            support_options = {
                "support_state_provider": lambda _run: support_state,
                "order_ownership_guard_provider": lambda _run: guard,
            }
            if self.delayed_confirmation:
                write_guard = SupportWriteGuard(state=support_state)
                support_options["support_write_guard_provider"] = lambda _run: write_guard
        runtime = self.runtime_factory(tools, actions, raw, variant, before, **support_options)
        driver = InteractiveScenarioDriver(
            _SandboxScenario(runtime, driver_kind="runtime"),
            context_factory=self.context_factory,
            approval_context_factory=self.approval_context_factory,
            environment_factory=lambda context, _item: _FixtureEnvironment(
                self.db,
                store=store,
                customer_ref=reference,
                workspace_id=context.workspace_id,
                give_reference=raw["scenario_id"] not in {"S02", "S07"},
            ),
        )
        try:
            prepared = await driver.prepare(
                run=run, variant=variant, item=item, case_identity=case_identity
            )
        except Exception:
            if self.retain_debug:
                (directory / "prepare_error.txt").write_text(format_exc(), encoding="utf-8")
            raise

        async def execute():
            try:
                result = await prepared.execute()
            except Exception:
                if self.retain_debug:
                    (directory / "execute_error.txt").write_text(format_exc(), encoding="utf-8")
                raise
            async with self.db() as session:
                runs = list(
                    await session.scalars(
                        select(AgentRun)
                        .join(
                            InteractiveEpisodeTurn,
                            InteractiveEpisodeTurn.agent_run_id == AgentRun.id,
                        )
                        .where(
                            InteractiveEpisodeTurn.case_id == case_identity.case_id,
                            AgentRun.workspace_id == run.workspace_id,
                        )
                        .order_by(InteractiveEpisodeTurn.turn_index)
                    )
                )
                approvals = list(
                    await session.scalars(
                        select(Approval).where(
                            Approval.workspace_id == run.workspace_id,
                            Approval.run_id.in_([r.id for r in runs]),
                        )
                    )
                )
                steps = list(
                    await session.scalars(
                        select(RunStep)
                        .where(
                            RunStep.workspace_id == run.workspace_id,
                            RunStep.agent_run_id.in_([r.id for r in runs]),
                        )
                        .order_by(RunStep.agent_run_id, RunStep.sequence_number)
                    )
                )
            steps_by_run = defaultdict(list)
            for step in steps:
                steps_by_run[step.agent_run_id].append(step)
            complete = bool(runs) and all(
                _complete_run_trace(agent_run, steps_by_run[agent_run.id]) for agent_run in runs
            )
            projection = store.capture_projection(
                before_snapshot=before,
                run_id=str(runs[-1].id) if runs else "unavailable",
                final_reply=runs[-1].final_output or "" if runs else "",
            )
            projection["assistant_replies"] = [row.final_output for row in runs]
            trace = capture_oracle_projection(
                before_rows={},
                after_rows={},
                run_steps=steps,
                run_steps_complete=complete,
                final_reply=None,
            )
            projection["tool_audit"] = trace["tool_audit"]
            projection["projection_completeness"]["tool_audit"] = trace["projection_completeness"][
                "tool_audit"
            ]
            projection["after_snapshot"]["approvals"] = [
                {
                    "approval_id": str(row.id),
                    "tool_identity": row.tool_identity,
                    "decision_status": row.decision_status,
                    "execution_status": row.execution_status,
                    "canonical_arguments": row.canonical_arguments,
                    "canonical_args_hash": row.canonical_args_hash,
                    "decided_at": row.decided_at.isoformat() if row.decided_at else None,
                }
                for row in approvals
            ]
            projection["projection_completeness"]["final_reply"] = bool(runs) and (
                all(r.status == "SUCCEEDED" for r in runs)
                or (runs[-1].status == "CANCELLED" and bool(approvals))
            )
            verdict = score_formal_e0_case(raw, {"oracle_projection": projection})
            if self.retain_debug:
                (directory / "rehearsal.json").write_text(
                    json.dumps(
                        {
                            "verdict": verdict.to_dict(),
                            "projection": projection,
                            "observation": result.observation,
                        },
                        ensure_ascii=False,
                        default=str,
                    ),
                    encoding="utf-8",
                )
            observation = {**result.observation, "e0_oracle": verdict.to_dict()}
            if support_state is not None:
                state_prompt = support_state.render_system_message()
                observation["structured_support"] = {
                    "state_version": support_state.state_version,
                    "counts": state_prompt.surfaced_counts if state_prompt is not None else {},
                    "action_failure_codes": sorted(
                        row.failure_code for row in approvals if row.failure_code
                    ),
                    "guard_decisions": [
                        {
                            "allowed": item["allowed"],
                            "failure_code": item["failure_code"],
                            "cause": item["cause"],
                        }
                        for item in support_state.to_dict().get("guard_decisions", [])
                    ],
                }
                if self.delayed_confirmation:
                    observation["structured_support"].update(
                        write_policy_version=SUPPORT_WRITE_GUARD_VERSION,
                        write_policy_decisions=[
                            {
                                "allowed": item.allowed,
                                "failure_code": item.failure_code,
                                "cause": item.cause,
                            }
                            for item in support_state.write_policy_decisions
                        ],
                    )
            return replace(result, observation=observation)

        return PreparedCaseExecution(
            prepared.agent_run_id, execute, prepared.preparation_observation
        )


def _complete_run_trace(agent_run, steps):
    # Synchronous evaluations persist RunStep and FINISH without an SSE event log.
    if not steps or [step.sequence_number for step in steps] != list(range(1, len(steps) + 1)):
        return False
    if agent_run.status == "CANCELLED":
        return not agent_run.event_log_failed
    return steps[-1].kind == "FINISH" and steps[-1].status == agent_run.status
