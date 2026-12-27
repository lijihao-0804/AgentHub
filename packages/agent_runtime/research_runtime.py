"""Meter physical research sends against the parent Run and worker allocation."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Mapping
from dataclasses import is_dataclass, replace
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID
from weakref import WeakValueDictionary

from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ModelFamilyTokenEstimator,
)
from packages.agent_runtime.read_budget import read_budget
from packages.agent_runtime.research_checkpoint import ResearchCheckpoint
from packages.agent_runtime.research_sessions import ResearchSessions
from packages.agent_runtime.research_subagents import (
    DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD,
    ResearchSubagentOrchestrator,
    UnknownResearchOutcome,
    research_stop,
)
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount
from packages.agent_runtime.runtime_projection import (
    _BINDING_FAILURES,
    _cost_guard_failure,
    _usage_record,
)
from packages.agent_runtime.subagent_contract import worker_spend
from packages.agent_runtime.work_layer import RecordedToolCall
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.core.execution_context.dispatch import check_dispatch
from packages.knowledge.contracts import AUXILIARY_SELECTORS
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.errors import EmptyModelResponseError, ModelGatewayError
from packages.model_gateway.gateway import ModelGatewayService, _ambiguous
from packages.model_gateway.pilot_budget_models import SupportPilotBudget, SupportPilotRun
from packages.model_gateway.run_budget_adapter import (
    AttemptCostUpperBound,
    ModelAttemptBudgetError,
    ModelAttemptBudgetReservation,
)
from packages.tools.contracts import ToolResult, ToolSourceKind


def _check_worker_binding(budget):
    if code := budget.binding_failure:
        raise AgentHubError(code, "Research evaluation binding rejected.", 409)


def _micro(amount):
    return int((Decimal(str(amount)) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


def _run_limit(state):
    limits = [
        cfg["max_cost_micro_usd"]
        for cfg in (state["runtime"], state["spec"].runtime)
        if cfg.get("max_cost_micro_usd") is not None
    ]
    return min(limits, default=None)


def _allocation(state):
    runtime = state["spec"].runtime
    cfg = runtime.get("subagents") or runtime.get("research_subagents") or {}
    return cfg.get("parent_budget_micro_usd", DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD)


def _enforced(state):
    return (
        _run_limit(state) is not None
        or _allocation(state) != DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD
    )


def _remaining(state):
    limit = _run_limit(state)
    records = state.get("usage_records", [])
    if _cost_guard_failure(records, limit, rounds_completed=state.get("model_round_count", 0)):
        return 0
    if limit is None:
        return None
    return max(0, limit - sum(_micro(item["cost"]["amount"]) for item in records))


class _WorkerAttempt:
    """One logical request. The gateway reserves separately for each physical send."""

    def __init__(self, graph, state, budget, adapter, local_bound, checkpoint=None):
        self.graph = graph
        self.reads = read_budget(graph, state)
        self.state = state
        self.budget = budget
        self.adapter = adapter
        self.local_bound = local_bound
        self.checkpoint = checkpoint
        self.pending = None

    async def reserve_attempt(self, context, profile, request, **kwargs):
        if self.checkpoint and worker_spend.get().dispatch_uncertain:
            raise UnknownResearchOutcome
        if await self.graph._stop_if_requested() is not None:
            raise asyncio.CancelledError
        # Serialize sibling quote transactions, never the provider calls. The
        # gateway enters complete synchronously after reservation and slot check.
        async with self.graph._research_reservation_lock:
            _check_worker_binding(self.reads)
            spend = worker_spend.get()
            available = spend.limit - spend.charged
            remaining = _remaining(self.state)
            if remaining is not None:
                available = min(available, remaining)
            if available <= 0:
                raise ValueError("Run budget exhausted")
            ceiling = Decimal(available).scaleb(-6)
            try:
                reservation = await self.budget.reserve_attempt(
                    context, profile, request, max_cost_usd=ceiling, **kwargs
                )
            except ModelAttemptBudgetError as exc:
                if exc.code in {
                    "RUN_BUDGET_ATTEMPT_REPLAYED",
                    "RUN_BUDGET_CASE_ATTEMPT_REPLAYED",
                    "RUN_BUDGET_ATTEMPT_CONFLICT",
                }:
                    # No matching committed child receipt. The original dispatch
                    # may have completed before the read node crashed.
                    spend.usd_complete = False
                    spend.dispatch_uncertain = True
                raise
        if (
            not isinstance(reservation, ModelAttemptBudgetReservation)
            or reservation.workspace_id != UUID(str(context.workspace_id))
            or reservation.run_id != self.graph.run.id
            or not isinstance(reservation.cost_upper_bound, AttemptCostUpperBound)
            or reservation.cost_upper_bound.currency != "USD"
            or reservation.cost_upper_bound.amount > ceiling
            or reservation.attempt_kind != kwargs["attempt_kind"]
        ):
            raise ValueError("Invalid research reservation")
        self.pending = reservation
        return reservation

    async def mark_unknown_outcome(self, reservation):
        if self.pending is reservation:
            # A gateway fence failed before adapter entry. No provider dispatch.
            self.pending = None
            return
        await self.budget.mark_unknown_outcome(reservation)

    async def complete(self, profile, credential, request):
        # The gateway can retry a timeout within this same process. Do not
        # overwrite an ambiguous durable dispatch with a second physical send.
        if self.checkpoint and worker_spend.get().dispatch_uncertain:
            raise UnknownResearchOutcome
        reservation = self.pending
        if self.budget is None:
            if await self.graph._stop_if_requested() is not None:
                raise asyncio.CancelledError
            bound = self.local_bound
        else:
            if reservation is None:
                raise ValueError("Missing research reservation")
            bound = reservation.cost_upper_bound.amount
        await check_dispatch()
        _check_worker_binding(self.reads)
        spend = worker_spend.get()
        hold = _micro(bound) if bound is not None else 0
        remaining = _remaining(self.state)
        if (
            spend.charged >= spend.limit
            or hold > spend.limit - spend.charged
            or (remaining is not None and (bound is None or hold > remaining))
        ):
            raise ValueError("Research attempt exceeds remaining budget")
        # Atomic on the graph event loop. Other delegates see in-flight holds too.
        record = {
            "source": "research_subagent",
            "attempt_status": "UNKNOWN",
            "provider": credential.provider,
            "model": profile.model,
            "model_profile_id": str(profile.id),
            "worker_slot": spend.slot,
            "usage": None,
            "cost": {"amount": bound, "currency": "USD", "is_estimate": True}
            if bound is not None
            else None,
        }
        records = self.state.setdefault("usage_records", [])
        if binding := self.state.get("_child_binding"):
            record["child_binding"] = binding
            record["child_receipt"] = canonical_json_hash(
                {
                    "binding": binding,
                    "slot": spend.slot,
                    "ordinal": len(records),
                }
            )
        records.append(record)
        self.graph.usage_records = records
        spend.charged += hold
        if self.checkpoint:
            try:
                await self.checkpoint.mark_pending(spend.slot)
                await check_dispatch()
                if await self.graph._stop_if_requested() is not None:
                    raise asyncio.CancelledError
            except (Exception, asyncio.CancelledError) as exc:
                # No adapter entry. Release only this local hold. A competing
                # writer or lost commit acknowledgement still requires review.
                records.remove(record)
                spend.charged -= hold
                spend.dispatch_uncertain = True
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise UnknownResearchOutcome from exc
        if self.reads.binding_failure:
            # The sibling failed while our checkpoint was being written. No
            # provider entry occurred; the terminal trace replaces this intent.
            records.remove(record)
            spend.charged -= hold
            _check_worker_binding(self.reads)
        self.pending = None
        try:
            response = await self.adapter.complete(profile, credential, request)
        except asyncio.CancelledError:
            spend.dispatch_uncertain = True
            record["attempt_status"] = "CANCELLED"
            if bound is None:
                spend.usd_complete = False
            raise
        except EmptyModelResponseError as exc:
            record["attempt_status"] = "FAILED"
            if exc.response is not None:
                self._settle(record, exc.response, spend, hold, bound)
            elif bound is None:
                spend.usd_complete = False
            raise
        except Exception as exc:
            if isinstance(exc, OSError) or (isinstance(exc, ModelGatewayError) and _ambiguous(exc)):
                spend.dispatch_uncertain = True
                record["dispatch_uncertain"] = True
            # A checkpointed send cannot be retried. Preserve its pending state
            # for Run finalization even if the parent stops before observation.
            record["attempt_status"] = (
                "UNKNOWN" if self.checkpoint and record.get("dispatch_uncertain") else "FAILED"
            )
            if bound is None:
                spend.usd_complete = False
            raise
        self._settle(record, response, spend, hold, bound)
        record["attempt_status"] = (
            "SUCCEEDED" if response.content.strip() or response.tool_calls else "FAILED"
        )
        if self.checkpoint:
            # Retain the receipt even if the next read or terminal commit crashes.
            try:
                await self.checkpoint.mark_pending(spend.slot)
            except asyncio.CancelledError:
                spend.dispatch_uncertain = True
                raise
            except Exception as exc:
                spend.dispatch_uncertain = True
                raise UnknownResearchOutcome from exc
        return response

    def _settle(self, record, response, spend, hold, bound):
        actual = _usage_record(response) or {}
        record["usage"] = actual.get("usage")
        cost = actual.get("cost")
        if cost and (not cost["amount"].is_finite() or cost["amount"] < 0):
            record.update(cost=None, attempt_status="FAILED")
            spend.usd_complete = False
            raise ValueError("Invalid research receipt")
        if cost is None or cost["currency"].upper() != "USD":
            # A committed reservation remains charged without a USD settlement.
            # Ordinary uncapped runs must expose the original receipt, even if absent.
            protected = self.budget is not None or _enforced(self.state)
            if cost is not None or not protected:
                record["cost"] = cost
                spend.usd_complete = False
            if cost is not None and protected:
                record["attempt_status"] = "FAILED"
                raise ValueError("Research receipt currency mismatch")
            return
        record["cost"] = cost
        spend.charged += _micro(cost["amount"]) - hold
        if bound is not None and cost["amount"] > bound:
            record["research_bound_exceeded"] = True
        if record.get("research_bound_exceeded") or spend.charged > spend.limit:
            record["attempt_status"] = "FAILED"
            raise ValueError("Research price exceeded trusted bound")


def _bound_budget(graph, state, arguments, factory):
    spend = worker_spend.get()
    # Stable, disjoint from ordinary small main-model round numbers. Identical
    # concurrent delegations deliberately collide and the durable ledger fences replay.
    identity = canonical_json_hash(
        {
            "research": arguments,
            "round": state.get("model_round_count", 0),
            "worker": spend.slot,
            "step": spend.calls,
        }
    )
    number = (1 << 120) + int(identity[:30], 16)
    budget = factory(graph.run, number)
    if (
        budget.is_bound_to_run(
            UUID(str(graph.context.workspace_id)), graph.run.id, f"round-{number}"
        )
        is not True
        or getattr(budget, "supports_pilot_budget", False)
        or not callable(getattr(budget, "mark_unknown_outcome", None))
    ):
        raise ValueError("Invalid research budget binding")
    return budget


async def _generate(graph, state, arguments, request, factory, local_bound, checkpoint=None):
    # Restored MA-08 children need no new admission. Any unfinished slot does.
    if _remaining(state) == 0:
        raise ValueError("Run budget exhausted")
    budget = _bound_budget(graph, state, arguments, factory) if factory is not None else None
    spec = state["spec"]
    plan = getattr(spec, "worker_model_plan", None) or spec.model_plan
    async with graph.service.session_factory() as session:
        key = (graph.run.workspace_id, graph.run.id)
        if key[0] != UUID(str(graph.context.workspace_id)):
            raise ValueError("Research workspace mismatch")
        if session is not None and (
            await session.get(SupportPilotRun, key) is not None
            or await session.get(SupportPilotBudget, key[0]) is not None
            or (budget is None and await session.get(RunBudgetAccount, key) is not None)
        ):
            raise ValueError("Protected Run requires its own reservation policy")
        gateway = graph.service.model_gateway_factory(session)
        if not isinstance(gateway, ModelGatewayService) or gateway.attempt_budget is not None:
            raise ValueError("Research requires an attempt-aware gateway")
        gateway = copy.copy(gateway)
        meter = _WorkerAttempt(graph, state, budget, gateway.adapter, local_bound, checkpoint)
        gateway.adapter = meter
        if budget is not None:
            gateway.attempt_budget = meter
        prepared = await gateway.prepare_resolved(
            graph.context, plan, request, operation="generate"
        )
    response = await prepared.generate_resolved(graph.context, plan, request)
    if worker_spend.get().dispatch_uncertain:
        # A later response cannot settle an earlier ambiguous dispatch.
        raise UnknownResearchOutcome
    # The orchestrator's standalone callback accounting must not reinterpret
    # foreign receipts or charge an already settled physical attempt twice.
    return replace(response, cost_estimate=None)


def _register_evidence(state, run_id, results, output, budget):
    bindings = {
        (str(s["knowledge_base_id"]), str(s["snapshot_id"]))
        for s in state.get("effective_knowledge_snapshots", ())
    }
    unique = {}
    estimate = ApproxTokenEstimator().estimate
    for data in results:
        rows, refs = data.get("results"), data.get("evidence_refs")
        if not isinstance(rows, list) or not isinstance(refs, list) or len(rows) > 10:
            continue
        plan = assemble_evidence_plan(rows, refs, budget=budget, estimator=estimate)
        if plan is None:
            continue
        for entry in plan.registry.values():
            ref = entry["reference"]
            key = (ref["knowledge_base_id"], ref["snapshot_id"])
            if key in bindings:
                identity = (*key, ref["document_revision_id"], ref["chunk_id"])
                previous = unique.setdefault(identity, entry)
                if previous and previous["record"].get("snippet") != entry["record"].get("snippet"):
                    unique[identity] = None
    sequence = state.get("rag_evidence_sequence", 0)
    if not unique or type(sequence) is not int or not 0 <= sequence < 99999:
        return
    prefix = f"R{sequence + 1:05d}E"
    if "turn_transcript" in state:
        prefix = f"T{run_id.hex[:20]}{prefix}"
    entries = [entry for entry in unique.values() if entry][:10]
    plan = assemble_evidence_plan(
        [e["record"] for e in entries],
        [e["reference"] for e in entries],
        budget=budget,
        estimator=estimate,
        citation_prefix=prefix,
    )
    registry = state.get("rag_evidence_registry", {})
    if plan and plan.registry and not set(plan.registry).intersection(registry):
        state["rag_evidence_registry"] = {**registry, **plan.registry}
        state["rag_evidence_sequence"] = sequence + 1
        output["research_evidence"] = plan.payload


async def execute_research_subagents(graph, state, arguments):
    runtime = state["runtime"]
    spec = state["spec"]
    cfg = spec.runtime.get("subagents") or spec.runtime.get("research_subagents") or {}
    # A published role can explicitly bind an MCP revision hidden from the
    # parent prompt. Workers are still restricted to that exact read allowlist.
    available = dict(state.get("tool_definitions", {}))
    if cfg.get("templates"):
        available = {**state.get("deferred_tools", {}), **available}
    if (
        runtime.get("support_answer_policy")
        or spec.runtime.get("support_answer_policy")
        or getattr(graph.service, "local_summary_experiment", None) is not None
        or cfg.get("enabled") is False
    ):
        return ToolResult.failure("RESEARCH_DISABLED", "Research delegation is disabled.")
    factory = getattr(graph.service, "model_attempt_budget_factory", None)
    remaining = _remaining(state)
    # Operator assertion covering every profile, retry and fallback in this version.
    upper = cfg.get("worker_attempt_upper_bound_micro_usd")
    # Publication materializes the default allocation even for ordinary
    # unbounded API runs. A customized delegation ceiling opts into hard USD checks.
    if (
        (factory is not None and not callable(factory))
        or (remaining == 0 and not getattr(graph, "_checkpoint_active", False))
        or (factory is None and _enforced(state) and upper is None)
        or (upper is not None and (type(upper) is not int or upper <= 0))
    ):
        return ToolResult.failure(
            "RESEARCH_BUDGET_UNAVAILABLE", "Research requires available Run reservations."
        )
    local_bound = Decimal(upper).scaleb(-6) if upper is not None else None
    if factory is not None and not hasattr(graph, "_research_reservation_lock"):
        graph._research_reservation_lock = asyncio.Lock()
    config = ContextBudgetConfig.from_runtime(runtime)
    worker_spec = spec
    plan = getattr(spec, "worker_model_plan", None)
    if plan:
        worker_policy = getattr(spec, "worker_context_policy", None)
        worker_runtime = (
            {**spec.runtime, "context_policy": worker_policy} if worker_policy else spec.runtime
        )
        worker_spec = (
            replace(spec, model_plan=plan, runtime=worker_runtime)
            if is_dataclass(spec)
            else SimpleNamespace(model_plan=plan, runtime=worker_runtime)
        )
    primary = worker_spec.model_plan.primary
    policy = ContextBudgetPolicy(
        worker_spec,
        config,
        estimator=ModelFamilyTokenEstimator.for_model(
            primary.provider,
            primary.model,
            # A dedicated worker profile has no observations from its own calls yet.
            # The parent scale was learned from a different frozen model plan.
            calibration_scale=(
                1.0 if plan is not None else float(state.get("token_calibration_scale", 1.0))
            ),
        ),
    )
    evidence = []
    incomplete_slots = set()
    checkpoint = None
    if getattr(graph, "_checkpoint_active", False):
        checkpoint = ResearchCheckpoint(graph, state, arguments, evidence, incomplete_slots)
        try:
            await checkpoint.prepare()
            # A committed stop also fences siblings that never started before a crash.
            stop = research_stop(checkpoint.completed_traces)
            if stop is not None:
                return stop
        except Exception:
            return ToolResult.failure("UNKNOWN_OUTCOME", "Child checkpoint unavailable.")
        state["_child_binding"] = checkpoint.binding

    reads = read_budget(graph, state)

    async def _worker_model_call(req):
        try:
            _check_worker_binding(reads)
            return await _generate(graph, state, arguments, req, factory, local_bound, checkpoint)
        finally:
            spend = worker_spend.get()
            if not spend.usd_complete:
                incomplete_slots.add(spend.slot)

    async def _worker_tool_exec(tool_name, tool_args, call_id):
        _check_worker_binding(reads)
        definition = available[tool_name]
        if (
            tool_name == definition.identity == "search_knowledge"
            and definition.source_kind is ToolSourceKind.BUILTIN
            and definition.retrieval_config.get("evidence_set_selector") in AUXILIARY_SELECTORS
        ):
            return ToolResult.failure(
                "RESEARCH_SELECTOR_DISABLED", "Nested model selection is unavailable."
            )
        # The orchestrator calls this only for the owner of a cache miss.
        async with reads.admit(graph, state) as refusal:
            _check_worker_binding(reads)
            if refusal is not None:
                return refusal
            with capture_auxiliary_model_calls(allow_unpriced=False):
                result = await graph._execute_published_read(
                    {**state, "tool_definitions": available},
                    {"name": tool_name, "arguments": tool_args, "tool_call_id": call_id},
                )
                if result.error_code in _BINDING_FAILURES:
                    reads.binding_failure = reads.binding_failure or result.error_code
        if (
            tool_name == definition.identity == "search_knowledge"
            and definition.source_kind is ToolSourceKind.BUILTIN
            and (
                "effective_knowledge_snapshots" in state
                or isinstance(result.data, Mapping)
                and "evidence_refs" in result.data
            )
            and not result.error_code
            and result.approval_execution != "UNKNOWN_OUTCOME"
        ):
            data = result.data if isinstance(result.data, Mapping) else {}
            rows, refs = data.get("results"), data.get("evidence_refs")
            bindings = {
                (str(s["knowledge_base_id"]), str(s["snapshot_id"]))
                for s in state.get("effective_knowledge_snapshots", ())
            }
            if (
                not isinstance(rows, list)
                or len(rows) > 10
                or assemble_evidence_plan(
                    rows,
                    refs,
                    budget=config.max_retrieval_tokens,
                    estimator=ApproxTokenEstimator().estimate,
                )
                is None
                or any(
                    (ref["knowledge_base_id"], ref["snapshot_id"]) not in bindings for ref in refs
                )
            ):
                return ToolResult.failure("INVALID_EVIDENCE", "Unbound research evidence.")
        return result

    def _observe_read(tool_name, result):
        definition = available[tool_name]
        if (
            tool_name == definition.identity == "search_knowledge"
            and definition.source_kind is ToolSourceKind.BUILTIN
            and isinstance(result.data, Mapping)
        ):
            if result.data not in evidence:
                evidence.append(result.data)
            if checkpoint:
                sources = checkpoint.sources.setdefault(worker_spend.get().slot, [])
                if result.data not in sources:
                    sources.append(result.data)

    async def _record_worker_artifact(
        tool_name: str, tool_args: dict[str, Any], call_id: str, result: ToolResult
    ) -> None:
        thread_id = getattr(graph.run, "thread_id", None)
        recorder = getattr(graph.service, "artifact_recorder", None)
        if thread_id is None or recorder is None or not isinstance(result.data, dict):
            return
        await recorder.record(
            workspace_id=graph.run.workspace_id,
            thread_id=thread_id,
            run_id=graph.run.id,
            created_by=graph.run.created_by,
            calls=(
                RecordedToolCall(
                    tool_identity=tool_name,
                    tool_call_id=call_id,
                    step_sequence=graph.sequence,
                    arguments=dict(tool_args),
                    data=result.data,
                    logical_call_id=canonical_json_hash(
                        {
                            "schema": 1,
                            "subagent_tool": True,
                            "tool_identity": tool_name,
                            "arguments": tool_args,
                        }
                    ),
                ),
            ),
        )

    async def _stage_output(role, text):
        offload = runtime.get("tool_output_offload") or {}
        if offload.get("enabled") is not True or not hasattr(graph, "_tool_artifacts"):
            return None
        manifests = state.setdefault("offloaded_tool_outputs", {})
        staged = await graph._tool_artifacts().stage(
            name=f"subagent:{role}",
            result=ToolResult.success(text),
            config=offload,
            budget=config.max_tool_result_tokens,
            manifests=manifests,
        )
        ref = staged.get("artifact_ref") if staged else None
        return ref if ref in manifests else None

    if not hasattr(graph, "_research_locks"):
        graph._research_locks = WeakValueDictionary()
    sessions = ResearchSessions(
        state.setdefault("research_sessions", {}),
        f"{graph.run.workspace_id}:{graph.run.id}",
        graph._research_locks,
    )
    cancel_event = asyncio.Event()

    from packages.agent_runtime.research_progress import progress_sink, watch_parent

    watcher = asyncio.create_task(watch_parent(graph, cancel_event))
    try:
        orchestrator = ResearchSubagentOrchestrator(
            parent_tools=available,
            model_call=_worker_model_call,
            tool_executor=_worker_tool_exec,
            parent_budget_micro_usd=_allocation(state),
            context_policy=policy,
            parent_constraints=cfg,
            checkpoint=checkpoint,
            sessions=sessions,
            stage_output=_stage_output,
            max_steps_per_worker=int(cfg.get("max_steps_per_worker", 4)),
            per_worker_timeout_seconds=float(cfg.get("per_worker_timeout_seconds", 45)),
            cancel_event=cancel_event,
            on_progress=progress_sink(graph),
            on_read=_observe_read,
            on_tool_result=_record_worker_artifact,
        )
        result = await orchestrator.execute(arguments)
        if incomplete_slots and isinstance(result.data, dict):
            for slot in incomplete_slots:
                result.data["subagent_results"][slot]["cost_micro_usd"] = None
            result.data["orchestration_metrics"]["total_cost_micro_usd"] = None
        if evidence and not result.error_code and isinstance(result.data, dict):
            _register_evidence(
                state, graph.run.id, evidence, result.data, config.max_retrieval_tokens
            )
        return result
    finally:
        state.pop("_child_binding", None)
        cancel_event.set()
        if not watcher.done():
            watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
