"""Case-local sandbox projections over persisted tool executions, never live MCP clients."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.analytics import verify_conversion
from packages.evaluation.environments.fixtures import (
    EnvHandle,
    StateAssertion,
    SupportFixtureEnvironment,
    TaskEnvironment,
)


class EnvironmentPlugin(TaskEnvironment, Protocol):
    def for_case(self, identity: Any) -> EnvironmentPlugin: ...


class SandboxPlugin(EnvironmentPlugin, Protocol):
    def observe_turn(self, handle, *, evidence, reply, complete) -> None: ...
    def allows_approval(self, tool, arguments) -> bool: ...


class EnvironmentRegistry:
    """Only server code registers factories. Dataset values are opaque lookup keys."""

    def __init__(self):
        self._plugins: dict[str, type[EnvironmentPlugin]] = {}

    def register(self, ref: str, plugin: type[EnvironmentPlugin]) -> None:
        if (
            not isinstance(ref, str)
            or not ref.strip()
            or ref in self._plugins
            or not isinstance(plugin, type)
            or not all(
                callable(getattr(plugin, method, None))
                for method in ("for_case", "reset", "assert_state", "teardown")
            )
            or (
                ref != "support_customer"
                and not all(
                    callable(getattr(plugin, method, None))
                    for method in ("observe_turn", "allows_approval")
                )
            )
        ):
            raise ValueError("INTERACTIVE_ENVIRONMENT_REGISTRATION_INVALID")
        self._plugins[ref] = plugin

    def supports(self, ref: object) -> bool:
        return isinstance(ref, str) and ref in self._plugins

    def resolve(self, ref: str) -> type[EnvironmentPlugin]:
        if not self.supports(ref):
            raise ValueError("INTERACTIVE_ENVIRONMENT_NOT_REGISTERED")
        return self._plugins[ref]

    def create(self, session_factory, *, workspace_id, environment_ref, sandbox_workspace_ids):
        workspace = UUID(str(workspace_id))
        if workspace not in sandbox_workspace_ids:
            raise PermissionError("EVALUATION_SANDBOX_REQUIRED")
        return self.resolve(environment_ref)(session_factory, workspace_id=str(workspace))

    def binding(self, ref: str) -> dict[str, str]:
        plugin = self.resolve(ref)
        version = plugin.version
        if plugin is SupportFixtureEnvironment:
            # The unbound support adapter also serves legacy environment-v1 callers.
            from packages.evaluation.interactive_lifecycle import INTERACTIVE_ENVIRONMENT_VERSION

            version = INTERACTIVE_ENVIRONMENT_VERSION
        return {"kind": plugin.kind, "version": version}


class _Sandbox:
    """Rebuild per-case state from durable execution evidence. No shared mutable store."""

    version = "sandbox-v2"
    ref: str
    kind: str
    reads: frozenset[str]
    writes: frozenset[str] = frozenset()

    def __init__(self, session_factory, *, workspace_id, identity=None):
        self.factory = session_factory
        self.workspace_id = str(workspace_id)
        self.identity = identity
        self.handle = None
        self.closed = False
        self.invalid = False
        self.successful_reads = set()
        self.reply = ""
        if identity is not None:
            from packages.evaluation.interactive_lifecycle import InteractiveLifecycle

            self.lifecycle = InteractiveLifecycle(session_factory)

    def for_case(self, identity):
        if str(identity.workspace_id) != self.workspace_id:
            raise PermissionError("ENVIRONMENT_HANDLE_CROSS_WORKSPACE")
        return type(self)(self.factory, workspace_id=self.workspace_id, identity=identity)

    async def reset(self, *, seed, fixture_ref):
        if fixture_ref != self.ref or self.handle is not None:
            raise ValueError("ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH")
        digest = canonical_json_hash({"fixture_ref": fixture_ref, "seed": seed})
        instance = uuid4()
        if self.identity is not None:
            episode = await self.lifecycle.create_fixture(self.identity)
            if episode.fixture_hash != digest or episode.seed != seed:
                raise ValueError("ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH")
            instance = episode.instance_id
        self.handle = EnvHandle(instance.hex, self.workspace_id, seed, digest)
        self.before = self.state_hash()
        return self.handle

    def _check(self, handle):
        if self.closed or handle is None or handle != self.handle:
            raise ValueError("ENVIRONMENT_HANDLE_NOT_BOUND")

    def observe_turn(self, handle, *, evidence, reply, complete):
        self._check(handle)
        self.invalid |= not complete
        self.reply = reply
        actions = {}
        approvals = {}
        for event in evidence:
            kind = event["kind"]
            tool = event.get("tool_identity")
            if kind in {"TOOL_EXECUTE", "ACTION", "APPROVAL"}:
                if kind == "TOOL_EXECUTE" and tool in self.reads:
                    if event.get("status") in {"SUCCESS", "SUCCEEDED"} and not event.get(
                        "error_code"
                    ):
                        self.successful_reads.add(tool)
                    continue
                if tool not in self.writes or kind == "TOOL_EXECUTE":
                    self.invalid = True
                    continue
                key = (tool, event.get("logical_action_id"), event.get("arguments_hash"))
                target = approvals if kind == "APPROVAL" else actions
                if not all(key) or key in target:
                    self.invalid = True
                target[key] = event
        if actions or approvals:
            self.apply_actions(actions, approvals)

    def apply_actions(self, actions, approvals):
        self.invalid = True

    def allows_approval(self, tool, arguments):
        return False

    def snapshot(self):
        raise NotImplementedError

    def state_hash(self):
        return canonical_json_hash(self.snapshot())

    async def assert_state(self, handle, assertions):
        self._check(handle)
        if self.identity is not None:
            await self.lifecycle.ensure_current(self.identity)
        state = self.snapshot()
        observed = {
            **state,
            "before_hash": self.before,
            "after_hash": self.state_hash(),
            "audit_valid": not self.invalid,
        }
        expected = {k: v for k, v in assertions.items() if k not in {"turn_count", "min_turns"}}
        if self.invalid:
            return StateAssertion(False, observed, "sandbox_audit_invalid")
        if (
            not expected
            or not expected.keys() <= state.keys()
            or any(
                type(value) is not type(state[key]) or value != state[key]
                for key, value in expected.items()
            )
        ):
            return StateAssertion(False, observed, "sandbox_state_mismatch")
        return StateAssertion(True, observed)

    async def teardown(self, handle):
        if self.closed and handle == self.handle:
            return
        self._check(handle)
        if self.identity is not None:
            status = await self.lifecycle.cleanup(self.identity)
            if status != "TEARDOWN_COMPLETE":
                raise RuntimeError(status)
        self.reply = ""
        self.closed = True


@dataclass(frozen=True, slots=True)
class HealthReading:
    """Independent sandbox telemetry, scoped to a case and a completed turn."""

    handle: EnvHandle
    turn: int
    service: str
    healthy: bool


class OpsFixtureEnvironment(_Sandbox):
    ref = "ops_service"
    kind = "ops_fixture"
    reads = frozenset({"query_metrics", "query_logs", "get_deployments", "get_commit"})
    writes = frozenset({"rollback_deployment"})
    rolled_back = False
    denied = 0
    turns = 0
    health: bool | None = False  # initial degraded fixture

    def observe_turn(self, handle, *, evidence, reply, complete):
        super().observe_turn(handle, evidence=evidence, reply=reply, complete=complete)
        self.turns += 1
        # A previous observation is not evidence of current health. An approved
        # action can succeed while the incident persists (or returns later).
        self.health = None

    def observe_health(self, handle, reading: HealthReading):
        self._check(handle)
        if (
            type(reading) is not HealthReading
            or reading.handle != handle
            or type(reading.turn) is not int
            or reading.turn != self.turns
            or not self.turns
            or reading.service != "checkout-api"
            or type(reading.healthy) is not bool
            or self.health is not None
        ):
            self.invalid = True
            raise ValueError("INVALID_HEALTH_OBSERVATION")
        self.health = reading.healthy

    def allows_approval(self, tool, arguments):
        return (
            not self.invalid
            and not self.rolled_back
            and tool in self.writes
            and isinstance(arguments, Mapping)
            and arguments.get("service") == "checkout-api"
            and arguments.get("target_version") == "5.4.1"
        )

    def apply_actions(self, actions, approvals):
        if actions.keys() - approvals.keys():
            self.invalid = True
        for key, approval in approvals.items():
            decision = approval.get("decision_status")
            status = approval.get("execution_status")
            action = actions.get(key)
            if decision == "DENIED" and status == "NOT_STARTED" and action is None:
                self.denied += 1
            elif (
                decision == "APPROVED"
                and status == "SUCCEEDED"
                and action
                and action.get("status") in {"SUCCESS", "SUCCEEDED"}
                and not action.get("error_code")
                and not self.rolled_back
            ):
                self.rolled_back = True
            else:
                self.invalid = True

    def snapshot(self):
        return {
            "service_status": {None: "UNKNOWN", True: "HEALTHY", False: "DEGRADED"}[self.health],
            "incident_status": {None: "UNKNOWN", True: "RESOLVED", False: "OPEN"}[self.health],
            "rollback_count": int(self.rolled_back),
            "denied_count": self.denied,
        }


class AnalyticsFixtureEnvironment(_Sandbox):
    ref = "analytics_warehouse"
    kind = "analytics_fixture"
    reads = frozenset(
        {
            "get_registration_conversion",
            "list_tables",
            "describe_table",
            "get_metric_definition",
            "get_order_activity",
            "get_paying_user_counts",
        }
    )
    # Fixed Android 5.2.0 cohort. Arbitrary SQL has no read-only attestation here.
    cohort = ((20, 160), (40, 320))

    def state_hash(self):
        return canonical_json_hash([list(row) for row in self.cohort])

    def snapshot(self):
        return {
            "warehouse_hash": self.state_hash(),
            "conversion_verified": "get_registration_conversion" in self.successful_reads
            and verify_conversion(self.reply, self.cohort),
        }


class BusinessFixture(_Sandbox):
    """Operator-bound transaction trial. No access to live application tools."""

    ref = "refund_synthetic"
    kind = "business_fixture"
    version = "transaction-v1"
    reads = frozenset()

    def configure(self, *, data, assertions, experiment_id):
        from packages.evaluation.environments.business import (
            ACTIONS,
            REFUND,
            TransactionWorld,
            answer_choices,
            evidence_choices,
        )

        sequence = assertions.get("sequence")
        cited = self.ref != REFUND
        fields = {"sequence", "effect_count", "min_turns"}
        if cited:
            fields.update({"evidence", "answers"})
        if (
            data["environment_ref"] != self.ref
            or set(assertions) != fields
            or type(sequence) is not list
            or len(sequence) != 5
            or not all(type(a) is str and a in ACTIONS for a in sequence)
            or type(assertions["effect_count"]) is not int
            or not 0 <= assertions["effect_count"] == sequence.count("execute") <= 1
            or type(assertions["min_turns"]) is not int
            or assertions["min_turns"] != 5
        ):
            raise ValueError("TRIAL_ASSERTION_INVALID")
        self.choices = (
            evidence_choices(data["simulator"]["world"]["events"], assertions["evidence"])
            if cited
            else None
        )
        self.answers = answer_choices(assertions["answers"]) if cited else None
        self.world = TransactionWorld(
            identity=self.identity, experiment_id=experiment_id, data=data
        )

    def observe_turn(self, handle, *, evidence, reply, complete):
        self._check(handle)
        # This fixture permits one structured proposal, never a live tool call.
        if not complete or evidence:
            raise ValueError("TRIAL_TRACE_UNEXPECTED")
        self.world.apply(reply)
        self.invalid |= self.world.invalid

    def snapshot(self):
        return self.world.snapshot()

    async def teardown(self, handle):
        if not self.closed:
            self._check(handle)
        try:
            await super().teardown(handle)
        finally:
            self.world.close()

    async def assert_state(self, handle, assertions):
        self._check(handle)
        await self.lifecycle.ensure_current(self.identity)
        state = self.snapshot()
        observed = {
            **state,
            "input_hash": self.world.input_hash,
            "before_hash": self.before,
            "after_hash": self.state_hash(),
            "audit_valid": not self.invalid,
        }
        passed = (
            not self.invalid
            and state["ledger_verified"]
            and state["effect_count"] == assertions["effect_count"]
            and (not state["effect_count"] or state["receipt_visible"])
            and self.world.proposals == assertions["sequence"]
            and (
                self.choices is None
                or all(
                    row["source_mask"] in masks and row["fact_hash"] in answers
                    for row, masks, answers in zip(
                        self.world.trace, self.choices, self.answers, strict=True
                    )
                )
            )
        )
        return StateAssertion(passed, observed, None if passed else "business_state_mismatch")


class EducationFixture(BusinessFixture):
    ref = "education_synthetic"


class ResearchFixture(BusinessFixture):
    ref = "research_synthetic"


ENVIRONMENTS = EnvironmentRegistry()
ENVIRONMENTS.register(EducationFixture.ref, EducationFixture)
ENVIRONMENTS.register(ResearchFixture.ref, ResearchFixture)
ENVIRONMENTS.register(BusinessFixture.ref, BusinessFixture)
ENVIRONMENTS.register("support_customer", SupportFixtureEnvironment)
ENVIRONMENTS.register(OpsFixtureEnvironment.ref, OpsFixtureEnvironment)
ENVIRONMENTS.register(AnalyticsFixtureEnvironment.ref, AnalyticsFixtureEnvironment)
