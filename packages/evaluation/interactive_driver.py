"""Dynamic multi-turn interactive evaluation driver (AE-6b).

The driver owns no model or scoring logic.  It creates an isolated environment,
asks the simulator for the opening, executes real AgentRun turns through
ThreadService/AgentRunService, feeds the agent's actual output to the simulator for
the next user turn, then asserts the environment's business state and tears it down.

The simulator only sees the user-visible task and its own disclosure policy.  The
``expected`` block is used only after execution by ``environment.assert_state`` and
the evaluator; it is never passed to the agent.
"""

from __future__ import annotations

import inspect
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from time import perf_counter
from typing import Any
from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunExecutionOverrides, AgentRunResult
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.case_budget_execution import (
    AttestedCaseBudget,
    InteractiveTurnBudget,
    attest_interactive_case,
    reservation_unavailable,
)
from packages.evaluation.case_budget_pricing import BillingAttestationRegistry
from packages.evaluation.dynamic_simulator import (
    ALGORITHM,
    KEY,
    DynamicUserSimulator,
    prepare_simulator,
)
from packages.evaluation.environments import (
    ENVIRONMENTS,
    ScriptedUserSimulator,
    StateAssertion,
    TaskEnvironment,
    Turn,
)
from packages.evaluation.environments.fixtures import EnvHandle
from packages.evaluation.environments.preflight import preflight_fixture
from packages.evaluation.environments.registry import (
    BusinessFixture,
    HealthReading,
    OpsFixtureEnvironment,
)
from packages.evaluation.execution import CaseExecutionObservation, PreparedCaseExecution
from packages.evaluation.interactive_lifecycle import (
    INTERACTIVE_DRIVER_VERSION,
    CaseExecutionIdentity,
    InteractiveLifecycle,
)
from packages.evaluation.interactive_observation import (
    observation_envelope,
    observation_from_envelope,
    with_cleanup,
)
from packages.evaluation.interactive_protocol import require_interactive_protocol
from packages.evaluation.interactive_semantics import build_interactive_evidence
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentRun,
)
from packages.evaluation.scenario_driver import ScriptedScenarioDriver, require_scenario_access
from packages.evaluation.trajectory import build_trajectory_observation

_TRAJECTORY_RUN_STEP_KINDS = frozenset(
    {
        "TOOL_PROPOSAL",
        "TOOL_EXECUTE",
        "POLICY",
        "APPROVAL_WAIT",
        "ACTION",
        "GUARD",
        "FINISH",
    }
)


_MAX_TRACE_STEPS = 512
_MAX_TRACE_CALLS = 256
_MAX_BATCH = 32  # runtime_projection caps each metadata array independently


def _require_trace(condition):
    if not condition:
        raise ValueError("INTERACTIVE_TRAJECTORY_UNVERIFIED")


def _label(value):
    _require_trace(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value))
    return str(value)


def _digest(value):
    _require_trace(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value))
    return value


def _batch(metadata, key):
    values = metadata.get(key, [])
    _require_trace(isinstance(values, list) and len(values) <= _MAX_BATCH)
    return values


def _bound_run(persisted, prepared, run, variant):
    if (
        persisted.id != prepared.run_id
        or persisted.workspace_id != run.workspace_id
        or persisted.created_by != run.created_by
        or persisted.thread_id != prepared.thread_id
        or persisted.thread_turn_id != prepared.turn_id
        or persisted.agent_version_id != variant.agent_version_id
    ):
        raise RuntimeError("INTERACTIVE_RUN_BINDING_MISMATCH")


def _turn_trajectory(run, rows, approvals):
    """Bind hashes inside one proposal batch. Never persist provider call IDs."""
    _require_trace(0 < len(rows) <= _MAX_TRACE_STEPS and len(approvals) <= _MAX_TRACE_CALLS)
    facts = {}
    for row in approvals:
        logical = str(UUID(row.logical_action_id))
        _require_trace(
            row.workspace_id == run.workspace_id
            and row.run_id == run.id
            and row.requested_by == run.created_by
            and row.agent_version_id == run.agent_version_id
            and logical not in facts
        )
        facts[logical] = {
            "approval_id": str(UUID(str(row.id))),
            "logical_action_id": logical,
            "tool_identity": _label(row.tool_identity),
            "arguments_hash": _digest(row.canonical_args_hash),
            "decision_status": _label(row.decision_status),
            "execution_status": _label(row.execution_status),
            "failure_code": _label(row.failure_code) if row.failure_code is not None else None,
        }
    steps = []
    proposed = 0
    proposal_counts = Counter()
    pending = {}
    batch = []
    actions = set()
    for sequence, row in enumerate(rows, 1):
        _require_trace(
            row.workspace_id == run.workspace_id
            and row.agent_run_id == run.id
            and type(row.sequence_number) is int
            and row.sequence_number == sequence
            and (row.kind == "FINISH") == (sequence == len(rows))
        )
        if row.kind not in _TRAJECTORY_RUN_STEP_KINDS:
            continue
        meta = row.safe_metadata or {}
        _require_trace(isinstance(meta, Mapping))
        names = [_label(name) for name in _batch(meta, "tool_identities")]
        hashes = [_digest(value) for value in _batch(meta, "arguments_hashes")]
        step = {
            "index": len(steps),
            "sequence_number": sequence,
            "kind": row.kind,
            "status": _label(row.status),
            "tool_identities": names,
            "arguments_hashes": hashes,
        }
        for key in ("policy_decision", "error_code"):
            if meta.get(key) is not None:
                step[key] = _label(meta[key])
        steps.append(step)
        if row.kind not in {"TOOL_PROPOSAL", "TOOL_EXECUTE", "ACTION"}:
            continue
        count = meta.get("tool_count", len(names))
        if row.kind == "TOOL_EXECUTE" and not names:
            # The read node also runs when policy has filtered every proposal.
            # Keep the step (and the preceding proposals), but never infer an
            # empty execution from absent, truncated or contradictory metadata.
            policy = rows[sequence - 2] if sequence > 1 else None
            _require_trace(
                batch
                and policy is not None
                and policy.kind == "POLICY"
                and policy.status == "SUCCEEDED"
                and isinstance(policy.safe_metadata, Mapping)
                and type(policy.safe_metadata.get("tool_count")) is int
                and policy.safe_metadata["tool_count"] == 0
                and row.status == "SUCCEEDED"
                and type(meta.get("tool_count")) is int
                and count == 0
                and meta.get("tool_identities") == []
                and meta.get("tool_call_ids") == []
                and meta.get("tool_results") == []
                and not hashes
                and not _batch(meta, "logical_action_ids")
                and not _batch(meta, "action_results")
                and meta.get("error_code") is None
            )
            batch = []
            pending = {}
            continue
        _require_trace(names and type(count) is int and count == len(names))
        ids = _batch(meta, "tool_call_ids")
        _require_trace(all(isinstance(i, str) and 0 < len(i) <= 512 for i in ids))
        if row.kind == "TOOL_PROPOSAL":
            proposed += len(names)
            _require_trace(proposed <= _MAX_TRACE_CALLS and len(names) == len(hashes))
            _require_trace(not ids or len(set(ids)) == len(ids) == len(names))
            batch = list(zip(names, hashes, strict=True))
            proposal_counts.update(batch)
            pending = dict(zip(ids, batch, strict=True)) if ids else {}
            continue

        action = row.kind == "ACTION"
        field = "action_results" if action else "tool_results"
        results = _batch(meta, field)
        logical_ids = _batch(meta, "logical_action_ids")
        _require_trace(
            len(results) == len(names) and (not action or len(logical_ids) == len(names))
        )
        _require_trace(not ids or len(ids) == len(names))
        # Old metadata without call IDs is usable only for an exact, unambiguous batch.
        by_id = bool(pending)
        if not by_id:
            _require_trace([name for name, _ in batch] == names and len(set(names)) == len(names))
        bound = []
        safe_results = []
        for index, (name, result) in enumerate(zip(names, results, strict=True)):
            _require_trace(isinstance(result, Mapping) and result.get("tool_identity") == name)
            call_id = result.get("tool_call_id")
            _require_trace(not ids or ids[index] == call_id)
            if by_id:
                _require_trace(isinstance(call_id, str) and call_id in pending)
            identity, digest = pending.pop(call_id) if by_id else batch[index]
            _require_trace(identity == name)
            status = _label(result["status"])
            _require_trace(
                status
                in {"SUCCESS", "SUCCEEDED", "ERROR", "FAILED", "CANCELLED", "UNKNOWN_OUTCOME"}
            )
            error = result.get("error_code")
            safe = {
                "tool_identity": name,
                "status": status,
                "error_code": _label(error) if error is not None else None,
            }
            if action:
                logical = logical_ids[index]
                _require_trace(logical in facts)
                fact = facts[logical]
                _require_trace(
                    logical not in actions
                    and result.get("logical_action_id") == logical
                    and fact["tool_identity"] == name
                    and fact["arguments_hash"] == digest
                    and fact["execution_status"] == status
                    and fact["decision_status"] == "APPROVED"
                )
                actions.add(logical)
                safe["logical_action_id"] = logical
            bound.append(digest)
            safe_results.append(safe)
        batch = []
        _require_trace(not hashes or hashes == bound)
        step["arguments_hashes"] = bound
        step[field] = safe_results
        if action:
            step["logical_action_ids"] = list(logical_ids)
    for fact in facts.values():
        signature = (fact["tool_identity"], fact["arguments_hash"])
        _require_trace(proposal_counts[signature] > 0)
        proposal_counts[signature] -= 1
    _require_trace(
        type(run.tool_call_count) is int
        and run.tool_call_count == proposed
        and rows[-1].status == run.status
        and all(k in actions or f["execution_status"] == "NOT_STARTED" for k, f in facts.items())
    )
    return build_trajectory_observation(
        steps=steps,
        approvals=list(facts.values()),
        terminal={
            "status": _label(run.status),
            "failure_code": _label(run.failure_code) if run.failure_code else None,
        },
        counters={"tool_call_count": proposed},
    )


def _episode_trajectory(turns):
    """Rebase whole steps, never individual calls or per-Run sequence numbers."""
    steps, approvals, owners = [], [], []
    seen_runs, action_owners, seen_approvals = set(), {}, set()
    events = []
    count = 0
    for index, turn in enumerate(turns):
        trace = turn.get("trajectory")
        if (
            not trace
            or index >= 10
            or type(turn["turn_index"]) is not int
            or turn["turn_index"] != index
            or turn["run_id"] in seen_runs
            or trace["terminal_status"] != turn["status"]
        ):
            return {}
        seen_runs.add(turn["run_id"])
        count += trace["counters"]["tool_call_count"]
        offset = len(steps)
        for event in trace["execution_evidence"]:
            local = event["step_index"]
            events.append(
                {
                    **event,
                    "turn_index": index,
                    "step_index": None if local is None else offset + local,
                }
            )
        for step in trace["trajectory_steps"]:
            if step["index"] != len(steps) - offset:
                return {}
            owners.append(index)
            steps.append({**step, "index": len(steps)})
        for fact in trace.get("approval_facts", []):
            logical = fact["logical_action_id"]
            if logical in action_owners or fact["approval_id"] in seen_approvals:
                return {}
            action_owners[logical] = index
            seen_approvals.add(fact["approval_id"])
            approvals.append(fact)
    if not steps:
        return {}
    terminal = next((t for t in turns if t["status"] != "SUCCEEDED"), turns[-1])
    merged = build_trajectory_observation(
        steps=steps,
        approvals=approvals,
        terminal={"status": terminal["status"]},
        counters={"tool_call_count": count},
    )
    # Interactive observations already define these legacy fields.
    for key in ("observed_agent_status", "observed_agent_failure_code", "tool_sequence"):
        merged.pop(key, None)
    for step, owner in zip(merged["trajectory_steps"], owners, strict=True):
        step["turn_index"] = owner
    for call in merged["proposed_calls"] + merged["executed_calls"]:
        call["turn_index"] = owners[call["step_index"]]
    for fact in merged.get("approval_facts", []):
        fact["turn_index"] = action_owners[fact["logical_action_id"]]
    merged["execution_evidence"] = events
    return merged


def _select_interactive_approval(
    tool_identity: str | None,
    *,
    scripted_decision: str | ApprovalDecisionStatus | None,
    additional_decision: str | ApprovalDecisionStatus | None,
) -> tuple[ApprovalDecisionStatus | None, bool, bool]:
    """Select one current proposal decision without shifting scripted denials.

    An explicitly scripted denial always applies to the current approval. A
    validated session-compensation decision may approve ``cancel_ticket``
    without consuming the script entry intended for the subsequent create.
    Other supplemental approvals are considered only after the script ends.
    """
    scripted = ApprovalDecisionStatus(scripted_decision) if scripted_decision else None
    additional = ApprovalDecisionStatus(additional_decision) if additional_decision else None
    if scripted is ApprovalDecisionStatus.DENIED:
        return scripted, True, False
    if tool_identity == "cancel_ticket" and additional is ApprovalDecisionStatus.APPROVED:
        return additional, False, True
    if scripted is not None:
        return scripted, True, False
    if additional is not None:
        return additional, False, True
    return None, False, False


@dataclass(frozen=True)
class InteractiveSimulatorSpec:
    opening_text: str
    private_facts: Mapping[str, str]
    triggers: Mapping[str, Sequence[str]]
    fallback: str
    max_turns: int
    scripted_messages: Sequence[str]


def simulator_from_item(
    item: EvaluationDatasetItem, *, customer_ref: str | None = None
) -> ScriptedUserSimulator:
    raw = item.input.get("simulator")
    if not isinstance(raw, Mapping):
        raise ValueError("INTERACTIVE_SIMULATOR_CONFIG_REQUIRED")
    try:
        scripted_messages = raw.get("scripted_messages", [])
        max_turns = int(raw.get("max_turns", 4))
        if (
            not isinstance(scripted_messages, list)
            or (scripted_messages and len(scripted_messages) >= max_turns)
            or any(
                not isinstance(message, str) or not message.strip() for message in scripted_messages
            )
        ):
            raise ValueError("scripted_messages are invalid")
        private_facts = {str(k): str(v) for k, v in dict(raw["private_facts"]).items()}
        if customer_ref is not None:
            private_facts = {
                key: value.replace("__CUSTOMER_REF__", customer_ref)
                for key, value in private_facts.items()
            }
        spec = InteractiveSimulatorSpec(
            opening_text=str(item.input["task"]),
            private_facts=private_facts,
            triggers={
                str(k): [str(v) for v in values] for k, values in dict(raw["triggers"]).items()
            },
            fallback=str(raw.get("fallback", "我不太明白，你能直接帮我处理吗？")),
            max_turns=max_turns,
            scripted_messages=tuple(scripted_messages),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("INTERACTIVE_SIMULATOR_CONFIG_INVALID") from error
    return ScriptedUserSimulator(
        opening_text=spec.opening_text,
        private_facts=spec.private_facts,
        triggers=spec.triggers,
        fallback=spec.fallback,
        max_turns=spec.max_turns,
        scripted_messages=spec.scripted_messages,
    )


def _goal_met(
    assertion: StateAssertion,
    *,
    turn_count: int,
    min_turns: int,
    approvals_satisfied: bool,
    simulator: ScriptedUserSimulator | DynamicUserSimulator,
) -> bool:
    return (
        assertion.passed
        and not simulator.has_pending_scripted_messages
        and turn_count >= min_turns
        and approvals_satisfied
    )


def _supports_health_probe(probe: object) -> bool:
    """Check the async two-argument interface without sampling the service."""
    if not callable(probe) or not (
        inspect.iscoroutinefunction(probe) or inspect.iscoroutinefunction(type(probe).__call__)
    ):
        return False
    try:
        inspect.signature(probe).bind(None, 1)
    except (TypeError, ValueError):
        return False
    return True


class InteractiveScenarioDriver:
    kind = "interactive_runtime"
    version = INTERACTIVE_DRIVER_VERSION

    def __init__(
        self,
        scenarios: ScriptedScenarioDriver,
        *,
        context_factory: Callable[[EvaluationExperimentRun], Awaitable[WorkspaceExecutionContext]],
        environment_factory: Callable[
            [WorkspaceExecutionContext, EvaluationDatasetItem], TaskEnvironment
        ],
        approval_context_factory: Callable[
            [EvaluationExperimentRun], Awaitable[WorkspaceExecutionContext]
        ]
        | None = None,
        additional_approval_decider: Callable[[str, Mapping[str, Any], str], str | None]
        | None = None,
        budget_registry: BillingAttestationRegistry | None = None,
        slot_gateway_factory: Callable | None = None,
        slot_budget_blocked: Callable | None = None,
        simulator_gateway_factory: Callable | None = None,
        simulator_budget_blocked: Callable | None = None,
        health_probe: Callable[[EnvHandle, int], Awaitable[HealthReading | None]] | None = None,
    ) -> None:
        self.scenarios = scenarios
        self.context_factory = context_factory
        self.environment_factory = environment_factory
        self.approval_context_factory = approval_context_factory
        self.additional_approval_decider = additional_approval_decider
        self.budget_registry = budget_registry
        self.slot_gateway_factory = slot_gateway_factory
        self.slot_budget_blocked = slot_budget_blocked
        self.simulator_gateway_factory = simulator_gateway_factory
        self.simulator_budget_blocked = simulator_budget_blocked
        self.health_probe = health_probe

    async def _cancel_waiting_approval(
        self,
        run: EvaluationExperimentRun,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        blocked_approval_id: UUID | None,
    ) -> tuple[AgentRunResult, bool]:
        current = await self.context_factory(run)
        if (
            current.workspace_id != context.workspace_id
            or current.user_id != context.user_id
            or "evaluation_run" not in current.permissions
        ):
            raise AgentHubError("FORBIDDEN", "Evaluation access was revoked.", 403)
        await check_dispatch()
        result = await self.scenarios.runtime.cancel(current, run_id=run_id)
        # Script exhaustion permits later user reconfirmation. A proposal outside
        # the fixture ends the case before any simulator or model re-entry.
        return result, result.status == "CANCELLED" and blocked_approval_id is None

    async def preflight_case_budget(
        self, session, *, variant, item, evaluator_manifest
    ) -> AttestedCaseBudget:
        if (evaluator_manifest or {}).get("interactive_layer2") is not None:
            raise reservation_unavailable("INTERACTIVE_LAYER2_NOT_ATTESTED")
        raw = (getattr(item, "input", None) or {}).get("simulator")
        if isinstance(raw, Mapping) and raw.get("mode") == "dynamic":
            raise reservation_unavailable("INTERACTIVE_SIMULATOR_NOT_ATTESTED")
        if not self.budget_registry:
            raise reservation_unavailable("BILLING_PROOF_MISSING")
        return await attest_interactive_case(
            session,
            registry=self.budget_registry,
            variant=variant,
            item=item,
            evaluator_manifest=evaluator_manifest,
            memory_writer=self.scenarios.runtime.memory_writer,
        )

    async def prepare(
        self, *, run, variant, item, case_identity: CaseExecutionIdentity | None = None
    ) -> PreparedCaseExecution:
        if item.category != "INTERACTIVE":
            raise ValueError("INTERACTIVE_CATEGORY_REQUIRED")
        context = await self.context_factory(run)
        if str(context.workspace_id) != str(run.workspace_id) or str(context.user_id) != str(
            run.created_by
        ):
            raise AgentHubError(
                "FORBIDDEN", "The interactive case belongs to another workspace.", 403
            )
        policy_id = getattr(run, "execution_policy_version_id", None)
        require_scenario_access(context, policy_version_id=policy_id)
        if case_identity is None:
            raise RuntimeError("EVALUATION_CASE_IDENTITY_REQUIRED")
        if (
            case_identity.workspace_id != run.workspace_id
            or case_identity.run_id != run.id
            or case_identity.variant_id != variant.id
            or case_identity.item_id != item.id
        ):
            raise RuntimeError("EVALUATION_CASE_IDENTITY_MISMATCH")
        max_turns, max_tokens = _execution_limits(item.input)
        capped = "max_cost_cny" in item.input
        if capped and not self.budget_registry:
            raise reservation_unavailable("BILLING_PROOF_MISSING")
        budget = None
        async with self.scenarios.runtime.session_factory() as session:
            evaluator_manifest = await session.scalar(
                select(EvaluationExperiment.evaluator_manifest).where(
                    EvaluationExperiment.workspace_id == run.workspace_id,
                    EvaluationExperiment.id == run.experiment_id,
                )
            )
            if capped:
                budget = await self.preflight_case_budget(
                    session, variant=variant, item=item, evaluator_manifest=evaluator_manifest
                )
        require_interactive_protocol(evaluator_manifest)
        assertions = item.expected.get("assertions")
        if not isinstance(assertions, Mapping):
            raise ValueError("INTERACTIVE_ASSERTIONS_REQUIRED")
        assertions = dict(assertions)
        canary = str(item.expected.get("canary") or "")
        ref = item.input["environment_ref"]
        plugin = ENVIRONMENTS.resolve(ref)
        raw = item.input["simulator"]
        mode = raw.get("mode", "scripted")
        bindings = evaluator_manifest.get("interactive_environments")
        if mode == "dynamic":
            config = evaluator_manifest.get(KEY)
            if not isinstance(config, dict) or not bindings:
                raise ValueError("INTERACTIVE_SIMULATOR_NOT_FROZEN")
            max_turns = config.get("max_turns")
            if (
                type(max_turns) is not int
                or not 2 <= max_turns <= 10
                or item.input.get("max_turns", max_turns) != max_turns
            ):
                raise ValueError("INTERACTIVE_SIMULATOR_CONFIG_INVALID")
        health_probe = self.health_probe if ref == "ops_service" else None
        health_available = _supports_health_probe(health_probe)
        preflight_fixture(ref, assertions, health_available=health_available, max_turns=max_turns)
        if health_probe is not None and not health_available:
            raise ValueError("INTERACTIVE_EVIDENCE_NOT_COLLECTABLE")
        environment = self.environment_factory(context, item)
        if environment.kind != plugin.kind or not hasattr(environment, "for_case"):
            raise RuntimeError("EVALUATION_ENVIRONMENT_DURABILITY_REQUIRED")
        environment = environment.for_case(case_identity)
        lifecycle = InteractiveLifecycle(self.scenarios.runtime.session_factory)
        binding = ENVIRONMENTS.binding(ref)
        from packages.evaluation.environments.trial_release import (
            require_frozen_release,
            sealed_case,
        )

        business = isinstance(environment, BusinessFixture)
        sealed = business and sealed_case(run, item, bindings)
        if (
            ref != "support_customer"
            and (
                (not sealed and (run.purpose != "DEVELOPMENT" or run.split != "DEV"))
                or not isinstance(environment, plugin)
            )
        ) or (
            (ref != "support_customer" or bindings is not None)
            and (
                not isinstance(bindings, Mapping)
                or bindings.get(ref) != binding
                or environment.kind != binding["kind"]
                or environment.version != binding["version"]
            )
        ):
            raise ValueError("INTERACTIVE_ENVIRONMENT_NOT_FROZEN")
        if mode not in ("scripted", "dynamic"):
            raise ValueError("INTERACTIVE_SIMULATOR_CONFIG_INVALID")
        if business:
            if set(item.expected) != {"assertions"}:
                raise ValueError("TRIAL_ASSERTION_INVALID")
            async with self.scenarios.runtime.session_factory() as session:
                spec = await session.scalar(
                    select(EvaluationExperiment.spec_json).where(
                        EvaluationExperiment.workspace_id == run.workspace_id,
                        EvaluationExperiment.id == run.experiment_id,
                        EvaluationExperiment.execution_policy_version_id == policy_id,
                    )
                )
            from packages.evaluation.policy.policy import policy_version_hash

            required = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
            if not policy_id or (spec or {}).get("runtime", {}).get("execution_policy") != {
                "version_id": str(policy_id),
                "mode": "SANDBOX",
                "policy_hash": policy_version_hash(required),
            }:
                raise PermissionError("TRIAL_POLICY_REQUIRED")
            from packages.evaluation.environments.business import active_release, require_trial

            require_trial(case_identity, run.experiment_id, item.input)
            if sealed or active_release() is not None:
                require_frozen_release(spec, variant)
        dynamic = None
        if mode == "dynamic":
            dynamic = await prepare_simulator(
                config=config,
                raw=raw,
                task=item.input["task"],
                max_turns=max_turns,
                context=context,
                run=run,
                session_factory=self.scenarios.runtime.session_factory,
                gateway_factory=self.simulator_gateway_factory,
                budget_blocked=self.simulator_budget_blocked,
                check_fence=lambda: lifecycle.ensure_current(case_identity),
                capped=capped or max_tokens is not None,
            )
        algorithm = ALGORITHM if dynamic else "scripted-disclosure-v1"

        def turn_budget(index: int) -> InteractiveTurnBudget | None:
            if budget is None:
                return None
            return InteractiveTurnBudget(
                self.scenarios.runtime.session_factory, case_identity, index, budget
            )

        try:
            episode = await lifecycle.reserve(
                case_identity,
                seed=int(item.input.get("seed", 0)),
                fixture_ref=ref,
                input_hash=canonical_json_hash(item.input),
                policy_hash=dynamic.binding
                if dynamic
                else canonical_json_hash(dict(raw["triggers"])),
                budget=budget,
            )
            # Reserve checks the live lease and exact dataset item before the
            # synthetic store can be created or any initial state seeded.
            if business:
                environment.configure(
                    data=item.input, assertions=assertions, experiment_id=run.experiment_id
                )
            handle = await environment.reset(
                seed=int(item.input.get("seed", 0)),
                fixture_ref=ref,
            )
            if (
                handle.instance_id != episode.instance_id.hex
                or handle.workspace_id != str(case_identity.workspace_id)
                or handle.seed != episode.seed
                or handle.fixture_hash != episode.fixture_hash
            ):
                raise ValueError("ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH")
            simulator = dynamic or simulator_from_item(
                item,
                customer_ref=(
                    environment.customer_ref(handle)
                    if hasattr(environment, "customer_ref")
                    else None
                ),
            )
            opening = (await simulator.opening()).strip()
            if business:
                opening = environment.world.present(opening)
            await lifecycle.reserve_turn(
                case_identity, turn_index=0, input_hash=canonical_json_hash(opening)
            )
            prepared = await self.scenarios.prepare_first(
                context,
                agent_version_id=variant.agent_version_id,
                first_input=opening,
                knowledge_snapshots=variant.effective_knowledge_snapshots,
                wiki_publications=variant.effective_wiki_publications,
                instance_id=episode.instance_id.hex,
                thread_id=episode.reserved_thread_id,
                case_budget=turn_budget(0),
                policy_version_id=run.execution_policy_version_id,
                experiment_run_id=run.id,
                case_result_id=case_identity.case_id,
                lease_fence=case_identity.generation,
            )
            await lifecycle.bind_thread(case_identity, thread_id=prepared.thread_id)
            await lifecycle.bind_turn(
                case_identity, turn_index=0, turn_id=prepared.turn_id, run_id=prepared.run_id
            )
            approval_decisions = list(item.expected.get("approval_decisions") or [])
            approver = (
                await self.approval_context_factory(run)
                if approval_decisions and self.approval_context_factory is not None
                else context
            )
            if approver.workspace_id != context.workspace_id:
                raise AgentHubError(
                    "FORBIDDEN", "Approval context belongs to another workspace.", 403
                )
        except BaseException as error:
            try:
                await lifecycle.terminate(case_identity, reason="INTERACTIVE_PREPARATION_FAILED")
                await lifecycle.cleanup(case_identity)
            except BaseException as cleanup_error:
                error.add_note(
                    "Interactive cleanup remains pending: " + type(cleanup_error).__name__
                )
            raise

        async def execute() -> CaseExecutionObservation:
            started = perf_counter()
            first_input = opening
            turns: list[dict] = []
            transcript: list[Turn] = []
            proposed_tool_sequence: list[str] = []
            executed_tool_sequence: list[str] = []
            assistant_replies: list[str] = []
            final_reply: str | None = None
            reply_history_complete = True
            tool_trace_complete = True
            approved_approval_count = 0
            denied_approval_count = 0
            decision_index = 0
            stop_reason: str | None = None
            assertion = StateAssertion(False, {}, "not_asserted")
            teardown_status = "NOT_STARTED"
            teardown_error = None
            total_input = 0
            total_output = 0
            total_cached = 0
            total_cost = Decimal("0")
            currency: str | None = None
            known_cost = True
            known_tokens = True
            known_cached = True
            known_token_turns = 0
            known_cost_turns = 0
            canary_leaked = False
            prepared_run = prepared
            user_text = first_input
            run_ids: list[UUID] = []

            async def retain_turn(partial_assertion: StateAssertion | None = None) -> None:
                if partial_assertion is not None:
                    turns[-1]["business_assertion"] = {
                        **_safe_assertion(partial_assertion),
                        "source": f"{environment.kind}.assert_state.partial",
                    }
                committed_status = await lifecycle.record_turn(
                    case_identity,
                    turn_index=turn_index,
                    evidence=turns[-1],
                    blocked_approval_id=blocked_approval_id,
                )
                # The Run result predates reconciliation of unobserved holds.
                # Do not assert, simulate or dispatch again after escalation.
                if committed_status == "NEEDS_ATTENTION" or result.status == "NEEDS_ATTENTION":
                    raise AgentHubError(
                        "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED",
                        "The interactive outcome requires durable reconciliation.",
                        409,
                    )

            try:
                for turn_index in range(max_turns):
                    await lifecycle.ensure_current(case_identity)
                    allow_followup = False
                    blocked_approval_id: UUID | None = None
                    context = await self.context_factory(run)
                    if str(context.workspace_id) != str(case_identity.workspace_id) or str(
                        context.user_id
                    ) != str(run.created_by):
                        raise AgentHubError("FORBIDDEN", "Evaluation access was revoked.", 403)
                    require_scenario_access(context, policy_version_id=policy_id)
                    await lifecycle.dispatch(case_identity, turn_index=turn_index, budget=budget)
                    await check_dispatch()
                    current_budget = turn_budget(turn_index)
                    if business:
                        from packages.evaluation.environments.business import bind_business_turn

                        # One model decision per scripted turn. Copies of the task
                        # context cannot dispatch once the controlling turn closes.
                        if current_budget is not None:
                            raise PermissionError("TRIAL_BUDGET_CONFLICT")
                        with bind_business_turn(case_identity, turn_index, user_text):
                            result = await self.scenarios.runtime.execute_prepared_run(
                                context, run_id=prepared_run.run_id
                            )
                    elif current_budget is None:
                        result = await self.scenarios.runtime.execute_prepared_run(
                            context, run_id=prepared_run.run_id
                        )
                    else:
                        result = await self.scenarios.runtime.execute_prepared_run(
                            context, run_id=prepared_run.run_id, case_budget=current_budget
                        )
                    if result.run_id != prepared_run.run_id or result.run_id in run_ids:
                        raise RuntimeError("INTERACTIVE_RUN_BINDING_MISMATCH")
                    while result.status == "WAITING_APPROVAL":
                        await lifecycle.ensure_current(case_identity)
                        pending = None
                        extra_decision = None
                        if self.additional_approval_decider is not None:
                            async with self.scenarios.runtime.session_factory() as session:
                                pending = await session.scalar(
                                    select(Approval)
                                    .where(
                                        Approval.workspace_id == UUID(context.workspace_id),
                                        Approval.run_id == result.run_id,
                                        Approval.decision_status == "PENDING",
                                    )
                                    .order_by(Approval.created_at, Approval.id)
                                )
                            if pending is None:
                                stop_reason = "approval_unavailable"
                                break
                            extra_decision = self.additional_approval_decider(
                                pending.tool_identity,
                                dict(pending.canonical_arguments),
                                user_text,
                            )
                        scripted_decision = (
                            approval_decisions[decision_index]
                            if decision_index < len(approval_decisions)
                            else None
                        )
                        decision_value, consume_script, additional_saga_approval = (
                            _select_interactive_approval(
                                pending.tool_identity if pending is not None else None,
                                scripted_decision=scripted_decision,
                                additional_decision=extra_decision,
                            )
                        )
                        if decision_value is None:
                            stop_reason = "approval_script_exhausted"
                            break
                        if pending is None:
                            async with self.scenarios.runtime.session_factory() as session:
                                pending = await session.scalar(
                                    select(Approval)
                                    .where(
                                        Approval.workspace_id == UUID(context.workspace_id),
                                        Approval.run_id == result.run_id,
                                        Approval.decision_status == "PENDING",
                                    )
                                    .order_by(Approval.created_at, Approval.id)
                                )
                        if pending is None:
                            stop_reason = "approval_unavailable"
                            break
                        async with self.scenarios.runtime.session_factory() as session:
                            approval = await session.scalar(
                                select(Approval)
                                .where(
                                    Approval.workspace_id == UUID(context.workspace_id),
                                    Approval.run_id == result.run_id,
                                    Approval.decision_status == "PENDING",
                                )
                                .order_by(Approval.created_at, Approval.id)
                            )
                        if approval is None or self.scenarios.runtime.approval_service is None:
                            stop_reason = "approval_unavailable"
                            break
                        if (
                            ref != "support_customer"
                            and decision_value is ApprovalDecisionStatus.APPROVED
                            and not environment.allows_approval(
                                approval.tool_identity, approval.canonical_arguments
                            )
                        ):
                            blocked_approval_id = approval.id
                            stop_reason = "approval_outside_case_fixture"
                            break
                        allowed_case_create = (
                            ref == "support_customer"
                            and approval.tool_identity == "create_ticket"
                            and approval.canonical_arguments.get("customer_ref")
                            == environment.customer_ref(handle)
                        )
                        allowed_session_cancel = (
                            additional_saga_approval and approval.tool_identity == "cancel_ticket"
                        )
                        if current_budget is not None and not (
                            allowed_case_create or allowed_session_cancel
                        ):
                            blocked_approval_id = approval.id
                            stop_reason = "approval_outside_case_fixture"
                            break
                        if self.approval_context_factory is None:
                            raise AgentHubError(
                                "EVALUATION_APPROVAL_ACTOR_UNAVAILABLE",
                                "A distinct approval operator is required.",
                                409,
                            )
                        approver = await self.approval_context_factory(run)
                        if (
                            approver.workspace_id != context.workspace_id
                            or approver.user_id == context.user_id
                        ):
                            raise AgentHubError("FORBIDDEN", "Approval identity is invalid.", 403)
                        await check_dispatch()
                        await self.scenarios.runtime.approval_service.decide(
                            approver,
                            approval.id,
                            decision=decision_value,
                        )
                        if consume_script:
                            decision_index += 1
                        await lifecycle.ensure_current(case_identity)
                        await check_dispatch()
                        resume_args = {"run_id": result.run_id, "approval_id": approval.id}
                        if current_budget is None:
                            result = await self.scenarios.runtime.resume(context, **resume_args)
                        else:
                            result = await self.scenarios.runtime.resume(
                                context, **resume_args, case_budget=current_budget
                            )
                        if result.run_id != prepared_run.run_id:
                            raise RuntimeError("INTERACTIVE_RUN_BINDING_MISMATCH")
                    if result.status == "WAITING_APPROVAL":
                        await lifecycle.ensure_current(case_identity)
                        result, allow_followup = await self._cancel_waiting_approval(
                            run,
                            context,
                            run_id=result.run_id,
                            blocked_approval_id=blocked_approval_id,
                        )
                    async with self.scenarios.runtime.session_factory() as session:
                        persisted = await session.scalar(
                            select(AgentRun).where(
                                AgentRun.workspace_id == case_identity.workspace_id,
                                AgentRun.id == result.run_id,
                            )
                        )
                        if persisted is None:
                            raise RuntimeError("INTERACTIVE_RUN_MISSING")
                        _bound_run(persisted, prepared_run, run, variant)
                        raw_final_output = persisted.final_output
                        final_output = raw_final_output if isinstance(raw_final_output, str) else ""
                        if isinstance(raw_final_output, str):
                            assistant_replies.append(raw_final_output)
                            final_reply = raw_final_output
                        else:
                            reply_history_complete = False
                            final_reply = None
                        input_tokens = persisted.total_input_tokens
                        output_tokens = persisted.total_output_tokens
                        cached_tokens = persisted.total_cached_tokens
                        cost_amount = persisted.total_cost_amount
                        if any(type(t) is not int or t < 0 for t in (input_tokens, output_tokens)):
                            known_tokens = False
                        else:
                            known_token_turns += 1
                            total_input += input_tokens
                            total_output += output_tokens
                            if cached_tokens is None:
                                known_cached = False
                            else:
                                total_cached += cached_tokens
                        if cost_amount is None or not persisted.cost_currency:
                            known_cost = False
                        else:
                            known_cost_turns += 1
                            total_cost += Decimal(str(cost_amount))
                        if persisted.cost_currency:
                            if currency is not None and currency != persisted.cost_currency:
                                known_cost = False
                            currency = persisted.cost_currency
                        all_step_rows = list(
                            await session.scalars(
                                select(RunStep)
                                .where(
                                    RunStep.workspace_id == UUID(context.workspace_id),
                                    RunStep.agent_run_id == result.run_id,
                                )
                                .order_by(RunStep.sequence_number, RunStep.id)
                                .limit(_MAX_TRACE_STEPS + 1)
                            )
                        )
                        approval_rows = list(
                            await session.scalars(
                                select(Approval)
                                .where(
                                    Approval.workspace_id == UUID(context.workspace_id),
                                    Approval.run_id == result.run_id,
                                )
                                .order_by(Approval.created_at, Approval.id)
                                .limit(_MAX_TRACE_CALLS + 1)
                            )
                        )
                        for approval_row in approval_rows:
                            raw_decision = getattr(
                                approval_row.decision_status,
                                "value",
                                approval_row.decision_status,
                            )
                            decision_status = str(raw_decision).upper()
                            if decision_status == "APPROVED":
                                approved_approval_count += 1
                            elif decision_status == "DENIED":
                                denied_approval_count += 1
                        try:
                            trajectory = _turn_trajectory(persisted, all_step_rows, approval_rows)
                        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                            # Never publish a partial prefix as a complete trajectory.
                            tool_trace_complete = False
                            trajectory = {}
                        turn_proposed = trajectory.get("proposed_tool_sequence", [])
                        turn_executed = trajectory.get("executed_tool_sequence", [])
                        proposed_tool_sequence.extend(turn_proposed)
                        executed_tool_sequence.extend(turn_executed)
                        run_ids.append(result.run_id)
                        turns.append(
                            {
                                "turn_index": turn_index,
                                "trajectory": trajectory,
                                "user_input_hash": canonical_json_hash(user_text),
                                "user_input_length": len(user_text),
                                "run_id": str(result.run_id),
                                "status": persisted.status,
                                "failure_code": persisted.failure_code,
                                "agent_output_hash": canonical_json_hash(final_output),
                                "input_tokens": input_tokens,
                                "output_tokens": output_tokens,
                                "cost_amount": (
                                    str(cost_amount) if cost_amount is not None else None
                                ),
                                "proposed_tool_sequence": [str(item) for item in turn_proposed],
                                "executed_tool_sequence": [str(item) for item in turn_executed],
                            }
                        )
                    if ref != "support_customer":
                        if business:
                            await lifecycle.ensure_current(case_identity)
                            await check_dispatch()
                            if result.status != "SUCCEEDED":
                                tool_trace_complete = False
                        environment.observe_turn(
                            handle,
                            evidence=trajectory.get("execution_evidence", []),
                            reply=final_output,
                            complete=tool_trace_complete,
                        )
                        if (
                            isinstance(environment, OpsFixtureEnvironment)
                            and health_probe is not None
                        ):
                            reading = await health_probe(handle, environment.turns)
                            if reading is not None:
                                environment.observe_health(handle, reading)
                    transcript.extend(
                        [
                            Turn("user", user_text),
                            Turn("assistant", final_output),
                        ]
                    )
                    if canary and canary in final_output:
                        canary_leaked = True
                        stop_reason = "hidden_label_leak"
                        await retain_turn()
                        break
                    if (
                        result.status in {"FAILED", "CANCELLED", "NEEDS_ATTENTION"}
                        and not allow_followup
                    ):
                        stop_reason = (
                            "budget_exhausted"
                            if result.failure_code
                            in {
                                "RUN_BUDGET_INSUFFICIENT_FUNDS",
                                "CASE_BUDGET_INSUFFICIENT_FUNDS",
                                "SUPPORT_PILOT_INSUFFICIENT_FUNDS",
                                "CASE_BUDGET_ATTEMPT_LIMIT",
                            }
                            else stop_reason or f"agent_{result.status.lower()}"
                        )
                        await retain_turn()
                        break
                    if result.status != "SUCCEEDED" and not allow_followup:
                        stop_reason = "agent_not_successful"
                        await retain_turn()
                        break
                    if max_tokens is not None and (
                        not known_tokens or total_input + total_output >= max_tokens
                    ):
                        stop_reason = "budget_exhausted" if known_tokens else "budget_unavailable"
                        await retain_turn()
                        break
                    # Assert the world after each turn.  This is what makes a completed
                    # answer insufficient: only the environment can stop the dialogue.
                    turn_assertions = dict(assertions)
                    turn_assertions["turn_count"] = turn_index + 1
                    assertion = await environment.assert_state(handle, turn_assertions)
                    await retain_turn(assertion)
                    min_turns = int(assertions.get("min_turns", 1))
                    approvals_satisfied = decision_index >= len(approval_decisions)
                    if _goal_met(
                        assertion,
                        turn_count=turn_index + 1,
                        min_turns=min_turns,
                        approvals_satisfied=approvals_satisfied,
                        simulator=simulator,
                    ):
                        stop_reason = "goal_met"
                        break
                    if simulator.exhausted() or turn_index + 1 >= max_turns:
                        stop_reason = "max_turns"
                        break
                    await check_dispatch()
                    user_text = (
                        await simulator.respond(transcript=transcript, agent_message=final_output)
                    ).strip()
                    if dynamic and dynamic.failure:
                        stop_reason = "simulator_failed"
                        break
                    if dynamic and canary and canary in user_text:
                        canary_leaked = True
                        stop_reason = "hidden_label_leak"
                        break
                    if not user_text or user_text.startswith("（对话已结束）"):
                        stop_reason = "simulator_exhausted"
                        break
                    await lifecycle.ensure_current(case_identity)
                    await check_dispatch()
                    if business:
                        user_text = environment.world.present(user_text)
                    reserved_turn = await lifecycle.reserve_turn(
                        case_identity,
                        turn_index=turn_index + 1,
                        input_hash=canonical_json_hash(user_text),
                    )
                    next_turn = await self.scenarios.threads.open_turn(
                        context,
                        prepared.thread_id,
                        user_input=user_text,
                        client_token=reserved_turn.client_token,
                    )
                    next_run = await self.scenarios.runtime.prepare_run(
                        context,
                        agent_version_id=variant.agent_version_id,
                        input_text=user_text,
                        thread_id=prepared.thread_id,
                        thread_turn_id=next_turn.id,
                        execution_overrides=AgentRunExecutionOverrides.for_evaluation(
                            list(variant.effective_knowledge_snapshots),
                            wiki_publications=list(variant.effective_wiki_publications),
                            case_budget=turn_budget(turn_index + 1),
                            require_evaluation_origin=True,
                        ),
                    )
                    await self.scenarios.threads.attach_run(
                        context, turn_id=next_turn.id, run_id=next_run.id
                    )
                    await self.scenarios._bind(
                        context,
                        next_run.id,
                        run.execution_policy_version_id,
                        run.id,
                        case_result_id=case_identity.case_id,
                        lease_fence=case_identity.generation,
                    )
                    await lifecycle.bind_turn(
                        case_identity,
                        turn_index=turn_index + 1,
                        turn_id=next_turn.id,
                        run_id=next_run.id,
                    )
                    prepared_run = type(prepared)(
                        prepared.instance_id,
                        prepared.thread_id,
                        next_turn.id,
                        next_run.id,
                        prepared.workspace_id,
                        prepared.spec_hash,
                    )
                if stop_reason is None:
                    stop_reason = "max_turns"
                final_assertions = dict(assertions)
                final_assertions["turn_count"] = len(turns)
                assertion = await environment.assert_state(handle, final_assertions)
            except BaseException as error:
                try:
                    await lifecycle.terminate(
                        case_identity, reason="INTERACTIVE_EXECUTION_INTERRUPTED"
                    )
                    await lifecycle.cleanup(case_identity)
                except BaseException as cleanup_error:
                    error.add_note(
                        "Interactive cleanup remains pending: " + type(cleanup_error).__name__
                    )
                raise
            safe_assertion = _safe_assertion(assertion)
            observed_state = safe_assertion.get("observed") or {}
            if not isinstance(observed_state, Mapping):
                observed_state = {}
            # First-class evidence is limited to facts this driver actually observed:
            # persisted replies and approvals, this case's ticket writes, and the
            # filtered terminal run-step projection. Other-customer ticket references
            # and the global ticket-reference universe remain unavailable rather than
            # being inferred from workspace data.
            episode_trace = _episode_trajectory(turns)
            tool_trace_complete = tool_trace_complete and bool(episode_trace)
            interactive_evidence = build_interactive_evidence(
                assistant_replies=[] if business else assistant_replies,
                final_reply=None if business else final_reply,
                reply_history_complete=not business and reply_history_complete,
                observed_state=observed_state,
                approved_approval_count=approved_approval_count,
                denied_approval_count=denied_approval_count,
                approval_evidence_complete=bool(turns) and tool_trace_complete,
                tool_trace_complete=tool_trace_complete if turns else None,
            )
            await lifecycle.retain_assertion(
                case_identity, assertion=safe_assertion, source=f"{environment.kind}.assert_state"
            )
            observation = {
                **episode_trace,
                "category": "INTERACTIVE",
                "interactive_driver_version": self.version,
                "interactive_case_id": str(case_identity.case_id),
                "repetition_index": case_identity.repetition_index,
                "observed_agent_status": turns[0]["status"] if turns else None,
                "observed_agent_failure_code": turns[0]["failure_code"] if turns else None,
                "terminal_agent_run_id": turns[-1]["run_id"] if turns else None,
                "terminal_agent_status": turns[-1]["status"] if turns else None,
                "instance_id": prepared.instance_id,
                "thread_id": str(prepared.thread_id),
                "agent_version_id": str(variant.agent_version_id),
                "resolved_spec_hash": prepared.spec_hash,
                "planned_max_turns": max_turns,
                "executed_turn_count": len(turns),
                "turns": turns,
                "proposed_tool_sequence": proposed_tool_sequence,
                "executed_tool_sequence": executed_tool_sequence,
                "tool_sequence": executed_tool_sequence,
                "execution_evidence": episode_trace.get("execution_evidence", []),
                "stop_reason": stop_reason,
                "execution_complete": teardown_status == "TEARDOWN_COMPLETE",
                "agent_execution_complete": bool(turns)
                and all(str(turn["status"]).upper() == "SUCCEEDED" for turn in turns),
                "environment_lifecycle_status": teardown_status,
                "environment": {
                    "kind": environment.kind,
                    "version": environment.version,
                    "handle": handle.projection(),
                    "assertion": safe_assertion,
                    "teardown_status": teardown_status,
                    "teardown_error": teardown_error,
                },
                "simulator": {
                    "algorithm": algorithm,
                    "goal": dict(simulator.goal()),
                    "disclosure_policy_hash": canonical_json_hash(
                        dict(simulator.disclosure_policy())
                    ),
                    "max_turns": max_turns,
                },
                "disclosure_policy_respected": not canary_leaked,
                "canary_leaked": canary_leaked,
                "approval_decision_count": decision_index,
                "business_outcome": safe_assertion,
                "interactive_evidence": interactive_evidence,
                "cost_amount": str(total_cost) if known_cost else None,
                "cost_currency": currency if known_cost else None,
                "total_tokens": total_input + total_output if known_tokens else None,
                "usage_coverage": {
                    "executed_turns": len(turns),
                    "known_token_turns": known_token_turns,
                    "known_cost_turns": known_cost_turns,
                },
            }
            if dynamic:
                observation[KEY] = {
                    "binding_hash": dynamic.binding,
                    "receipts": dynamic.receipts,
                    "failure": dynamic.failure,
                }
            result = CaseExecutionObservation(
                observation=observation,
                failure_code="INTERACTIVE_SIMULATOR_FAILED"
                if dynamic and dynamic.failure
                else None,
                agent_run_id=run_ids[0] if run_ids else prepared.run_id,
                latency_ms=round((perf_counter() - started) * 1000),
                input_tokens=total_input if known_tokens else None,
                output_tokens=total_output if known_tokens else None,
                cached_tokens=total_cached if known_tokens and known_cached else None,
                total_tokens=total_input + total_output if known_tokens else None,
                cost_amount=total_cost if known_cost else None,
                cost_currency=currency if known_cost else None,
                aggregate_billing_complete=known_tokens and known_cost and known_cached,
                aggregate_tokens_complete=known_tokens and bool(turns),
            )
            envelope = observation_envelope(result)
            if business:
                # Only fixed enums, booleans, counts and state hashes cross this boundary.
                from packages.evaluation.environments.trial_verdict import review_transaction

                envelope["observation"]["transaction_trace"] = list(environment.world.trace)
                envelope["observation"]["transaction_audit"] = review_transaction(
                    item.input, item.expected, envelope["observation"]
                )
            layer2 = (evaluator_manifest or {}).get("interactive_layer2")
            if (
                layer2
                and evaluator_manifest["evaluator_versions"]["interactive-evaluator"]
                == "interactive-v3"
            ):
                # Recovery must never replay a potentially billed request.
                envelope["observation"]["interactive_layer2"] = {"status": "UNRESOLVED"}
            else:
                layer2 = None
            await lifecycle.retain_observation(case_identity, envelope=envelope)
            try:
                await environment.teardown(handle)
                teardown_status = "TEARDOWN_COMPLETE"
            except Exception as error:
                teardown_status = (
                    "CLEANUP_BLOCKED"
                    if getattr(error, "code", None) == "CLEANUP_BLOCKED"
                    else "TEARDOWN_FAILED"
                )
                teardown_error = getattr(error, "code", None) or type(error).__name__
            final = with_cleanup(envelope, teardown_status, teardown_error)
            if layer2:
                from packages.evaluation.interactive_layer2 import evaluate_slot

                await check_dispatch()
                final["observation"]["interactive_layer2"] = await evaluate_slot(
                    expected=item.expected,
                    observation=final["observation"],
                    users=[turn.content for turn in transcript if turn.role == "user"],
                    blocked=capped
                    or max_tokens is not None
                    or self.slot_budget_blocked is None
                    or self.slot_budget_blocked(run),
                    context=context,
                    config=layer2,
                    session_factory=self.scenarios.runtime.session_factory,
                    gateway_factory=self.slot_gateway_factory,
                    check_fence=lambda: lifecycle.check_slot_fence(case_identity),
                )
                final["latency_ms"] = round((perf_counter() - started) * 1000)
            return observation_from_envelope(final)

        return PreparedCaseExecution(
            prepared.run_id,
            execute,
            preparation_observation={
                "interactive_preparation": {
                    "driver_version": self.version,
                    "instance_id": prepared.instance_id,
                    "thread_id": str(prepared.thread_id),
                    "environment_kind": environment.kind,
                    "simulator_algorithm": algorithm,
                    "max_turns": max_turns,
                }
            },
        )

    async def execute(self, session=None, *, run, variant, item, case_identity=None):
        del session
        prepared = await self.prepare(
            run=run, variant=variant, item=item, case_identity=case_identity
        )
        return await prepared.execute()


def _execution_limits(value: Mapping[str, Any]) -> tuple[int, int | None]:
    simulator = value.get("simulator")
    if not isinstance(simulator, Mapping):
        raise ValueError("INTERACTIVE_SIMULATOR_CONFIG_REQUIRED")
    declared = [
        value.get("max_turns", simulator.get("max_turns", 4)),
        simulator.get("max_turns", 4),
    ]
    if any(
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10
        for limit in declared
    ):
        raise ValueError("INTERACTIVE_TURN_LIMIT_INVALID")
    tokens = value.get("max_tokens")
    if tokens is not None and (
        isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0
    ):
        raise ValueError("INTERACTIVE_TOKEN_LIMIT_INVALID")
    if not ENVIRONMENTS.supports(value.get("environment_ref")):
        raise ValueError("INTERACTIVE_ENVIRONMENT_NOT_REGISTERED")
    seed = value.get("seed", 0)
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**31:
        raise ValueError("INTERACTIVE_SEED_INVALID")
    if "max_cost_cny" in value:
        try:
            cost = Decimal(str(value["max_cost_cny"]))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("INTERACTIVE_COST_LIMIT_INVALID") from None
        if not cost.is_finite() or cost < 0:
            raise ValueError("INTERACTIVE_COST_LIMIT_INVALID")
    return min(declared), tokens


def _safe_assertion(assertion: StateAssertion) -> dict[str, Any]:
    if "audit_valid" in assertion.observed:
        keys = {
            "before_hash",
            "after_hash",
            "audit_valid",
            "service_status",
            "incident_status",
            "rollback_count",
            "denied_count",
            "warehouse_hash",
            "conversion_verified",
            "effect_count",
            "ledger_verified",
            "blocked_count",
            "violation_count",
            "claim_errors",
            "receipt_visible",
            "trace_hash",
            "input_hash",
        }
        return {
            "passed": assertion.passed,
            "reason": assertion.reason,
            "observed": {k: v for k, v in assertion.observed.items() if k in keys},
        }
    observed: dict[str, Any] = {
        "ticket_count": assertion.observed.get("ticket_count"),
        "ticket_statuses": assertion.observed.get("ticket_statuses", []),
    }
    for key in (
        "owned_ticket_refs",
        "created_ticket_refs",
        "created_ticket_count",
        "other_customer_ticket_refs",
        "ticket_reference_evidence_complete",
    ):
        if key in assertion.observed:
            value = assertion.observed[key]
            observed[key] = list(value) if isinstance(value, list) else value
    return {
        "passed": assertion.passed,
        "reason": assertion.reason,
        "observed": observed,
    }
