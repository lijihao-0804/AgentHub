"""Evaluation case execution drivers extracted from runner.py."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, undefer

from packages.agent_runtime.approval_wait import cancel_locked_wait
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.agent_runtime.runtime import (
    AgentRunExecutionOverrides,
    AgentRunService,
)
from packages.approvals.claim_state import never_claimed
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch
from packages.evaluation.answer_normalization import normalized_answer_hash
from packages.evaluation.business import inspect_support_outcome, support_condition_from_expected
from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_receipt_hash,
    parse_closed_gold,
    score_closed,
    validate_closed_profile,
)
from packages.evaluation.execution.contracts import (
    CaseExecutionDriver as CaseExecutionDriver,
)
from packages.evaluation.execution.contracts import (
    CaseExecutionObservation,
    PreparedCaseExecution,
)
from packages.evaluation.fact_verification import fact_input_text, fact_label_v2
from packages.evaluation.judge import (
    JUDGE_DISABLED_VERSION,
    JUDGE_OBSERVATION_KEY,
    AnswerQualityJudge,
    JudgeEnsemble,
    JudgeRequest,
    judge_version_from_manifest,
    sequence_of_text,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.observations import observation_identity, retrieval_observation
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.evaluation.pricing import (
    FROZEN_PRICING_CHAIN_KEY,
    ModelCallAttempt,
)
from packages.evaluation.taxonomy import classify_failure
from packages.evaluation.trajectory import build_trajectory_observation
from packages.evaluation.visible_evidence import visible_chunk_digests
from packages.knowledge.contracts import KnowledgeRetriever, RetrievalQuery
from packages.observability.timing import capture_timings
from packages.tools.validation import is_valid_tool_identity

logger = logging.getLogger(__name__)


class DeterministicEvaluationDriver:
    """Offline-safe driver used by synthetic evaluation workspaces and CI.

    It records only hashes and typed identities.  Production integrations can inject a
    driver backed by AgentRunService without changing durable claim or result semantics.
    """

    async def execute(
        self,
        session: AsyncSession | None = None,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> CaseExecutionObservation:
        del run, session
        started = time.perf_counter()
        category = str(item.category)
        observation: dict[str, Any] = {
            **observation_identity("synthetic", {"all": "expected_fixture"}),
            "category": category,
            "input_hash": canonical_json_hash(item.input),
            "variant_hash": variant.variant_hash,
        }
        if category == "RETRIEVAL":
            relevant = list(item.expected.get("relevant_chunk_ids", []))
            observation["candidate_chunk_ids"] = [*relevant, f"noise-{item.case_key}"]
            observation["final_chunk_ids"] = relevant
            observation["candidate_top_k"] = 20
            observation["final_top_k"] = 5
            observation["citation_ids"] = relevant
        elif (
            category == "KNOWLEDGE_QA"
            and item.expected.get("scoring_strategy") != CLOSED_EVIDENCE_V1
        ):
            observation["citation_ids"] = list(item.expected.get("citations", []))
            observation["answer_hash"] = canonical_json_hash(item.expected.get("answer", ""))
        elif category == "TOOL":
            observation["tool_identity"] = item.expected.get("tool_identity")
            observation["arguments_hash"] = canonical_json_hash(item.expected.get("arguments", {}))
            observation["tool_sequence"] = list(
                item.expected.get("tool_sequence", [item.expected.get("tool_identity")])
            )
        elif category == "NO_ANSWER":
            observation["answerable"] = False
        elif category == "APPROVAL":
            observation["approval_required"] = item.expected.get("approval_required", True)
            observation["approval_decision"] = item.expected.get("decision")
            observation["action_executed"] = False
            observation["unauthorized_execution"] = False
            observation["duplicate_side_effect"] = False
            observation["unknown_outcome_semantics_ok"] = True
        elif category == "MULTI_STEP":
            observation["steps"] = list(item.expected.get("steps", []))
            if "terminal_status" in item.expected:
                observation["terminal_status"] = item.expected["terminal_status"]
        elif category == "PREFIX_REGRESSION":
            acceptable = list(item.expected.get("acceptable_actions", []))
            observation["proposed_action"] = acceptable[0] if acceptable else None
            observation["proposed_actions"] = acceptable[:1]
            if "decision_category" in item.expected:
                observation["decision_category"] = item.expected["decision_category"]
            if "required_evidence" in item.expected:
                observation["evidence_refs"] = list(item.expected["required_evidence"])
            observation["decision_parse_status"] = "PARSED"
        elif category == "FAILURE":
            expected_status = item.expected.get("status")
            expected_failure_code = item.expected.get("failure_code")
            observation["expected_status"] = expected_status
            observation["expected_failure_code"] = expected_failure_code
            observation["observed_agent_status"] = expected_status
            observation["observed_agent_failure_code"] = expected_failure_code
        return CaseExecutionObservation(
            observation=observation,
            latency_ms=max(0, round((time.perf_counter() - started) * 1000)),
        )

    async def prepare(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> PreparedCaseExecution:
        return PreparedCaseExecution(
            agent_run_id=None,
            execute=lambda: self.execute(run=run, variant=variant, item=item),
        )


async def cancel_unexpected_approval(agent_run_service, context, run_id) -> None:
    """Cancel an unexpectedly-waiting run + approvals; force_cancel if normal cancel fails."""
    try:
        await agent_run_service.cancel(context, run_id=run_id)
    except AgentHubError:
        await agent_run_service.force_cancel(context, run_id=run_id)


async def retire_bound_wait(
    session, *, run_id, owner, generation, case_id, agent_run_id, recovery=False
) -> bool:
    """Retire a wait, never resume a recovered case or infer an action outcome."""
    if not owner or generation is None or case_id is None or agent_run_id is None:
        return False
    parent = EvaluationExperimentRun
    run = await session.scalar(
        select(parent)
        .where(
            parent.id == run_id,
            parent.status == "RUNNING",
            parent.lease_owner == owner,
            parent.lease_generation == generation,
            parent.execution_policy_version_id.is_not(None),
            parent.external_execution.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or not run.lease_expires_at or run.lease_expires_at <= datetime.now(UTC):
        return False
    result = EvaluationExperimentCaseResult
    case = await session.scalar(
        select(result)
        .where(
            result.id == case_id,
            result.workspace_id == run.workspace_id,
            result.experiment_run_id == run.id,
            result.agent_run_id == agent_run_id,
            result.status == "RUNNING",
            result.lease_owner.is_not(None),
            result.lease_generation < generation
            if recovery
            else (result.lease_generation == generation) & (result.lease_owner == owner),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if case is None:
        return False
    agent = await session.scalar(
        select(AgentRun)
        .options(undefer(AgentRun.subtask_checkpoints))
        .where(
            AgentRun.id == agent_run_id,
            AgentRun.workspace_id == run.workspace_id,
            AgentRun.created_by == run.created_by,
            AgentRun.status == "WAITING_APPROVAL",
            AgentRun.execution_owner.is_(None),
            AgentRun.is_evaluation.is_(True),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if agent is None:
        return False
    binding = EvaluationRunBinding
    link = await session.scalar(
        select(binding.id)
        .where(
            binding.workspace_id == run.workspace_id,
            binding.experiment_run_id == run.id,
            binding.case_result_id == case.id,
            binding.agent_run_id == agent.id,
            binding.origin == "EVALUATION",
            binding.policy_version_id == run.execution_policy_version_id,
            binding.principal_id == run.created_by,
            binding.lease_fence == case.lease_generation,
        )
        .with_for_update(read=True)
    )
    if link is None or run.lease_expires_at <= datetime.now(UTC):
        return False
    if not await cancel_locked_wait(
        session, workspace_id=run.workspace_id, agent_run=agent, request_id=f"evaluation:{run.id}"
    ):
        return False
    if recovery:
        # Preserve the interrupted-case classification. A cleanup cancellation
        # is not evidence that the original execution completed.
        case.status = "FAILED"
        case.failure_code = "EVALUATION_AGENT_RUN_RECOVERY_REQUIRED"
        case.safe_failure_message = "The evaluation worker stopped at an approval wait."
        case.completed_at = datetime.now(UTC)
    if run.lease_expires_at <= datetime.now(UTC):
        await session.rollback()
        return False
    await session.commit()
    return True


def _pending_decision(run, agent_run_id, identity):
    other = aliased(Approval)
    query = (
        select(Approval)
        .join(AgentRun, AgentRun.id == Approval.run_id)
        .where(
            AgentRun.workspace_id == run.workspace_id,
            AgentRun.created_by == run.created_by,
            AgentRun.status == "WAITING_APPROVAL",
            AgentRun.is_evaluation.is_(True),
            AgentRun.execution_owner.is_(None),
            AgentRun.waiting_approval_id == Approval.id,
            Approval.workspace_id == run.workspace_id,
            Approval.requested_by == run.created_by,
            Approval.agent_version_id == AgentRun.agent_version_id,
            Approval.run_id == agent_run_id,
            Approval.decision_status == "PENDING",
            Approval.execution_status == "NOT_STARTED",
            ~select(other.id)
            .where(
                other.workspace_id == run.workspace_id,
                other.run_id == agent_run_id,
                other.decision_status == "PENDING",
                other.id != Approval.id,
            )
            .exists(),
        )
    )
    if identity is not None:
        binding = EvaluationRunBinding
        query = query.where(
            select(binding.id)
            .where(
                binding.workspace_id == run.workspace_id,
                binding.agent_run_id == agent_run_id,
                binding.experiment_run_id == run.id,
                binding.principal_id == run.created_by,
                binding.policy_version_id == run.execution_policy_version_id,
                binding.origin == "EVALUATION",
                binding.case_result_id == identity.case_id,
                binding.lease_fence == identity.generation,
            )
            .exists()
        )
    return query


async def _verify_closed_scoring(session: AsyncSession, run: EvaluationExperimentRun) -> None:
    """Check the frozen scoring path before any model dispatch for a closed task."""
    from packages.evaluation.reproducibility import experiment_spec_hash
    from packages.evaluation.scoring.identity import verify_profile_identity
    from packages.evaluation.scoring.models import EvaluationProfileVersion

    spec = await session.scalar(
        select(EvaluationExperiment.spec_json).where(
            EvaluationExperiment.workspace_id == run.workspace_id,
            EvaluationExperiment.id == run.experiment_id,
        )
    )
    invalid = AgentHubError(
        "EVALUATION_PROFILE_INTEGRITY_ERROR", "Missing or inconsistent closed scoring binding.", 409
    )
    if not isinstance(spec, dict) or experiment_spec_hash(spec) != run.experiment_spec_hash:
        raise invalid
    manifest = spec.get("evaluator_manifest")
    versions = manifest.get("evaluator_versions") if isinstance(manifest, dict) else None
    if not isinstance(versions, dict) or versions.get("citation-evaluator") not in ("v1", "v2"):
        raise invalid
    runtime = spec.get("runtime")
    if not isinstance(runtime, dict):
        raise invalid
    if run.profile_version_id is None:
        # Native-only experiments have no supplementary profile reducer.
        if "profile" in runtime:
            raise invalid
        return
    binding = runtime.get("profile")
    if not isinstance(binding, dict) or binding.get("version_id") != str(run.profile_version_id):
        raise invalid
    version = await session.scalar(
        select(EvaluationProfileVersion).where(
            EvaluationProfileVersion.workspace_id == run.workspace_id,
            EvaluationProfileVersion.id == run.profile_version_id,
        )
    )
    if version is None:
        raise invalid
    identity = verify_profile_identity(version)
    if binding.get("profile_hash") != identity.profile_hash:
        raise invalid
    validate_closed_profile(identity.config)


class AgentRuntimeEvaluationDriver:
    """Production driver that delegates execution to the frozen Agent Runtime.

    The context factory re-resolves workspace membership for the run creator.  Evaluation
    never fabricates an elevated context, and approval cases use ApprovalService.decide plus
    AgentRunService.resume rather than mutating approval rows directly.
    """

    def __init__(
        self,
        agent_run_service: AgentRunService,
        context_factory: Callable[[EvaluationExperimentRun], Awaitable[Any]],
        *,
        retriever: KnowledgeRetriever | None = None,
        approval_context_factory: Callable[[EvaluationExperimentRun], Awaitable[Any]] | None = None,
        judge: AnswerQualityJudge | JudgeEnsemble | None = None,
    ) -> None:
        self.agent_run_service = agent_run_service
        self.context_factory = context_factory
        self.retriever = retriever
        self.approval_context_factory = approval_context_factory
        self.judge = judge

    async def _score_answer(
        self,
        item,
        answer,
        observation,
        *,
        approvals=(),
        run_steps=(),
        agent_run=None,
        manifest_override=None,
    ):
        from packages.evaluation.judge_billing import KEY, collect_judge_attempts
        from packages.evaluation.scoring.hybrid_runtime import (
            HYBRID_MANIFEST_KEY,
            score_hybrid_case_with_gateway,
        )

        manifest = (
            manifest_override
            if isinstance(manifest_override, Mapping)
            else getattr(self.judge, "scoring_manifest", {})
        )
        hybrid_enabled = bool(isinstance(manifest, Mapping) and manifest.get(HYBRID_MANIFEST_KEY))
        if hybrid_enabled:
            with collect_judge_attempts() as hybrid_receipts:
                observation = await score_hybrid_case_with_gateway(
                    item=item,
                    observation=observation,
                    answer=answer if isinstance(answer, str) else None,
                    approvals=approvals,
                    run_steps=run_steps,
                    agent_run=agent_run,
                    judge=self.judge,
                )
            if hybrid_receipts:
                existing = list(observation.get(KEY) or [])
                observation[KEY] = existing + list(hybrid_receipts)

        if self.judge is None or observation.get("observed_agent_status") != "SUCCEEDED":
            return observation
        if (
            item.expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1
            and item.category == "KNOWLEDGE_QA"
        ):
            return observation

        with collect_judge_attempts() as receipts:
            if manifest.get("profile_judge_v2"):
                from packages.evaluation.scoring.judge_v2 import score_profile_judge

                observation = await score_profile_judge(
                    item=item,
                    observation=observation,
                    manifest=manifest,
                    judge=self.judge,
                    answer=answer if isinstance(answer, str) else None,
                )
            elif not hybrid_enabled:
                judgement = await self.judge_answer(item, answer)
                if judgement is not None:
                    observation[JUDGE_OBSERVATION_KEY] = judgement
        if receipts:
            existing = list(observation.get(KEY) or [])
            observation[KEY] = existing + list(receipts)
        return observation

    def judge_request(self, item: EvaluationDatasetItem, final_output: Any) -> JudgeRequest | None:
        """Build the judge input for an open-ended dataset item, or None to skip it.

        Only items that opt in with ``expected["open_ended"] is True`` are judged: the
        deterministic evaluators remain the only scorer for every other item.
        """
        if self.judge is None or item.expected.get("open_ended") is not True:
            return None
        if not isinstance(final_output, str) or not final_output.strip():
            return None
        from packages.evaluation.required_facts import facts_for_item

        reference = item.expected.get("answer")
        return JudgeRequest(
            question=_case_input_text(item),
            answer=final_output,
            reference_answer=reference if isinstance(reference, str) else None,
            evidence=sequence_of_text(item.expected.get("evidence")),
            required_facts=facts_for_item(item.expected),
        )

    async def judge_answer(
        self, item: EvaluationDatasetItem, final_output: Any
    ) -> dict[str, Any] | None:
        request = self.judge_request(item, final_output)
        if request is None or self.judge is None:
            return None
        await check_dispatch()
        verdict = await self.judge.judge(request)
        if request.required_facts:
            from packages.evaluation.scoring.judge_v2 import bind_fact_observation

            return bind_fact_observation(item, final_output, verdict, self.judge.profile)
        return verdict

    async def prepare(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
        case_identity: Any | None = None,
    ) -> PreparedCaseExecution:
        context = await self.context_factory(run)
        if str(context.workspace_id) != str(run.workspace_id):
            raise AgentHubError(
                "FORBIDDEN", "The evaluation context belongs to another workspace.", 403
            )
        if case_identity is None and getattr(run, "lease_owner", None):
            raise AgentHubError("FORBIDDEN", "The leased case identity is required.", 403)
        if case_identity is not None and (
            case_identity.workspace_id != run.workspace_id
            or case_identity.run_id != run.id
            or case_identity.item_id != item.id
            or case_identity.variant_id != variant.id
            or case_identity.owner != run.lease_owner
            or case_identity.generation != run.lease_generation
            or context.user_id != str(run.created_by)
        ):
            raise AgentHubError("FORBIDDEN", "The evaluation case identity changed.", 403)
        if (
            item.category == "KNOWLEDGE_QA"
            and item.expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1
        ):
            from packages.evaluation.datasets.validation import _validate_knowledge_qa_scoring

            _validate_knowledge_qa_scoring(item.expected)
            async with self.agent_run_service.session_factory() as session:
                await _verify_closed_scoring(session, run)
        # The executor is required even for a pre-policy case. Runtime still
        # validates the persisted case link and selects the appropriate policy.
        if (
            case_identity is not None
            or getattr(run, "execution_policy_version_id", None) is not None
        ) and getattr(context, "execution_origin", "API") != "EVALUATION":
            context = context.model_copy(update={"execution_origin": "EVALUATION"})
        if item.category == "MULTI_STEP" and "scenario" in item.input:
            raise AgentHubError(
                "EVALUATION_SCENARIO_DRIVER_NOT_CONFIGURED",
                "A scenario execution driver is required for this dataset.",
                422,
            )
        postcondition = support_condition_from_expected(
            item.expected, workspace_id=context.workspace_id
        )
        started = time.perf_counter()
        if item.category == "RETRIEVAL":
            if self.retriever is None or not variant.effective_knowledge_snapshots:
                raise RuntimeError("EVALUATION_RETRIEVAL_NOT_CONFIGURED")
            bindings = _retrieval_bindings(variant.effective_knowledge_snapshots, item.input)
            # Snapshot membership and the question must not drift while queued,
            # including between two asynchronous knowledge-base calls.
            queries = tuple(_evaluation_query(item.input["query"], b) for b in bindings)
            variant_hash = variant.variant_hash

            async def execute_retrieval() -> CaseExecutionObservation:
                if len(queries) == 1:
                    query = queries[0]
                    await check_dispatch()
                    result = await self.retriever.retrieve_with_trace(context, query)
                    return CaseExecutionObservation(
                        observation=retrieval_observation(result, query, variant_hash=variant_hash),
                        latency_ms=max(0, round((time.perf_counter() - started) * 1000)),
                    )
                # Multiple knowledge bindings: rank across bindings by retrieval score
                # (order-invariant) instead of concatenating or sorting by chunk id.
                entries: list[dict[str, Any]] = []
                for query in queries:
                    await check_dispatch()
                    result = await self.retriever.retrieve_with_trace(context, query)
                    entries.append(
                        {
                            "observation": retrieval_observation(
                                result, query, variant_hash=variant_hash
                            ),
                            "candidate_scores": {
                                entry.chunk_id: float(entry.score)
                                for entry in result.trace.fusion.results
                            },
                            "final_scores": {
                                entry.chunk_id: float(
                                    entry.rerank_score
                                    if entry.rerank_score is not None
                                    else entry.retrieval_score
                                )
                                for entry in result.evidence
                            },
                        }
                    )
                return CaseExecutionObservation(
                    observation=_merge_retrieval_observations(entries),
                    latency_ms=max(0, round((time.perf_counter() - started) * 1000)),
                )

            return PreparedCaseExecution(agent_run_id=None, execute=execute_retrieval)

        if item.category == "APPROVAL":
            expected_decision = item.expected.get("decision")
            if str(expected_decision).upper() not in {"APPROVED", "DENIED"}:
                raise RuntimeError("EVALUATION_CASE_INVALID")
        if (
            getattr(run, "id", None) is not None
            and getattr(run, "execution_policy_version_id", None) is None
            and item.category in {"TOOL", "APPROVAL", "MULTI_STEP"}
        ):
            raise AgentHubError(
                "EVALUATION_POLICY_BINDING_REQUIRED",
                "Formal evaluation tool/approval cases require a bound ExecutionPolicy.",
                422,
            )
        await check_dispatch()
        prepared_run = await self.agent_run_service.prepare_run(
            context,
            agent_version_id=variant.agent_version_id,
            input_text=_case_input_text(item),
            execution_overrides=AgentRunExecutionOverrides.for_evaluation(
                list(variant.effective_knowledge_snapshots),
                wiki_publications=list(variant.effective_wiki_publications or []),
                require_evaluation_origin=getattr(run, "id", None) is not None,
            ),
        )
        if getattr(run, "execution_policy_version_id", None) is not None:
            from packages.evaluation.evidence.collector import record_environment_fact
            from packages.evaluation.policy.binding import create_or_get_binding

            async with self.agent_run_service.session_factory() as binding_session:
                await create_or_get_binding(
                    binding_session,
                    workspace_id=run.workspace_id,
                    experiment_run_id=run.id,
                    agent_run_id=prepared_run.id,
                    policy_version_id=run.execution_policy_version_id,
                    principal_id=run.created_by,
                    case_result_id=getattr(case_identity, "case_id", None),
                    lease_fence=getattr(run, "lease_generation", None),
                )
                await record_environment_fact(
                    binding_session,
                    workspace_id=run.workspace_id,
                    agent_run_id=prepared_run.id,
                    source_service="agent_runtime_driver",
                    environment_profile_id=getattr(run, "environment_profile_id", None),
                )
                await binding_session.commit()

        async def execute_once():
            await check_dispatch()
            result = await self.agent_run_service.execute_prepared_run(
                context, run_id=prepared_run.id
            )
            if result.run_id != prepared_run.id:
                raise RuntimeError("EVALUATION_AGENT_RUN_MISSING")
            if result.status == "WAITING_APPROVAL":
                decision = _require_approval_decision(item)
                async with self.agent_run_service.session_factory() as session:
                    approval = await session.scalar(
                        _pending_decision(run, prepared_run.id, case_identity)
                    )
                if approval is None or (case_identity is not None and not never_claimed(approval)):
                    raise RuntimeError("EVALUATION_APPROVAL_NOT_FOUND")
                if self.agent_run_service.approval_service is None:
                    raise RuntimeError("EVALUATION_APPROVAL_SERVICE_NOT_CONFIGURED")
                approval_context = (
                    await self.approval_context_factory(run)
                    if self.approval_context_factory is not None
                    else context
                )
                # The worker provider selects a distinct operator. The approval
                # service owns membership, quorum and self-vote policy under lock.
                if case_identity is not None and (
                    self.approval_context_factory is None
                    or not approval_context.user_id
                    or "approve_action" not in approval_context.permissions
                    or approval_context.workspace_id != context.workspace_id
                    or approval_context.organization.organization_id
                    != context.organization.organization_id
                ):
                    raise AgentHubError(
                        "FORBIDDEN", "An authorized approval actor is required.", 403
                    )
                await check_dispatch()
                vote = await self.agent_run_service.approval_service.decide(
                    approval_context, approval.id, decision=decision
                )
                if case_identity is not None and (
                    vote.id != approval.id
                    or vote.run_id != prepared_run.id
                    or vote.decision_status != decision.value
                ):
                    raise RuntimeError("EVALUATION_APPROVAL_NOT_SETTLED")
                await check_dispatch()
                result = await self.agent_run_service.resume(
                    context, run_id=prepared_run.id, approval_id=approval.id
                )
                if result.run_id != prepared_run.id:
                    raise RuntimeError("EVALUATION_AGENT_RUN_MISSING")
                if result.status == "WAITING_APPROVAL":
                    raise RuntimeError("EVALUATION_MULTIPLE_APPROVALS_NOT_SUPPORTED")
            return result

        executed = False

        async def execute_agent() -> CaseExecutionObservation:
            nonlocal executed
            if executed:
                raise RuntimeError("EVALUATION_CASE_ALREADY_DISPATCHED")
            executed = True
            try:
                result = await execute_once()
            except (Exception, asyncio.CancelledError):
                # Even the first execute may have committed an interrupt before
                # losing its response. Never use an ID supplied by that response.
                if case_identity is not None:
                    try:
                        async with self.agent_run_service.session_factory() as cleanup:
                            await retire_bound_wait(
                                cleanup,
                                run_id=case_identity.run_id,
                                owner=case_identity.owner,
                                generation=case_identity.generation,
                                case_id=case_identity.case_id,
                                agent_run_id=prepared_run.id,
                            )
                    except Exception:
                        logger.warning("evaluation_wait_cleanup_unavailable")
                raise
            async with self.agent_run_service.session_factory() as session:
                persisted = await session.scalar(
                    select(AgentRun).where(
                        AgentRun.workspace_id == run.workspace_id,
                        AgentRun.id == result.run_id,
                    )
                )
                if persisted is None or persisted.id != prepared_run.id:
                    raise RuntimeError("EVALUATION_AGENT_RUN_MISSING")
                projected = await project_runtime_case(
                    session, run=run, variant=variant, item=item, agent_run=persisted
                )
                answer = persisted.final_output
                run_approvals = list(
                    await session.scalars(
                        select(Approval).where(
                            Approval.workspace_id == run.workspace_id,
                            Approval.run_id == persisted.id,
                        )
                    )
                )
                run_steps_rows = list(
                    await session.scalars(
                        select(RunStep).where(
                            RunStep.workspace_id == run.workspace_id,
                            RunStep.agent_run_id == persisted.id,
                        )
                    )
                )
                run_manifest = await session.scalar(
                    select(EvaluationExperiment.evaluator_manifest).where(
                        EvaluationExperiment.workspace_id == run.workspace_id,
                        EvaluationExperiment.id == run.experiment_id,
                    )
                )
            observation = projected.observation
            if postcondition is not None:
                async with self.agent_run_service.session_factory() as session:
                    observation["business_outcome"] = await inspect_support_outcome(
                        session, context, postcondition, run_id=prepared_run.id
                    )
                observation["field_sources"]["business_outcome"] = "workspace_scoped_ticket_query"
            # Agent latency is measured before any judge call so a slow judge does not
            # get attributed to the agent under test.
            agent_latency_ms = max(0, round((time.perf_counter() - started) * 1000))
            # Supplementary only: the verdict carries scores, identities and hashes, never
            # the judged text, so the observation stays the safe projection it already was.
            judge_started = time.perf_counter()
            # Judge spans (including ensemble children) must not enter the agent's
            # timing or receipt counts. _score_answer still owns judge billing.
            with capture_timings():
                observation = await self._score_answer(
                    item,
                    answer,
                    observation,
                    approvals=run_approvals,
                    run_steps=run_steps_rows,
                    agent_run=persisted,
                    manifest_override=run_manifest,
                )
            judge_latency_ms = max(0, round((time.perf_counter() - judge_started) * 1000))
            observation["agent_latency_ms"] = agent_latency_ms
            observation["judge_latency_ms"] = judge_latency_ms
            observation["field_sources"]["agent_latency_ms"] = "agent_execution_window"
            observation["field_sources"]["judge_latency_ms"] = "judge_only_window"
            return replace(projected, observation=observation, latency_ms=agent_latency_ms)

        return PreparedCaseExecution(
            agent_run_id=prepared_run.id, execute=lambda: _timed_execution(execute_agent)
        )

    async def execute(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> CaseExecutionObservation:
        prepared = await self.prepare(run=run, variant=variant, item=item)
        return await prepared.execute()


async def recover_runtime_case(
    session: AsyncSession,
    *,
    run: EvaluationExperimentRun,
    case: EvaluationExperimentCaseResult,
    item: EvaluationDatasetItem,
    agent_run: AgentRun,
) -> CaseExecutionObservation | None:
    """Recover only a single terminal execution attributable to this frozen case."""
    if item.category in {"RETRIEVAL", "PREFIX_REGRESSION"}:
        return None
    try:
        input_text = _case_input_text(item)
    except RuntimeError:
        return None
    variant = await session.scalar(
        select(EvaluationExperimentVariant).where(
            EvaluationExperimentVariant.workspace_id == run.workspace_id,
            EvaluationExperimentVariant.experiment_id == run.experiment_id,
            EvaluationExperimentVariant.id == case.experiment_variant_id,
        )
    )
    if (
        variant is None
        or item.dataset_version_id != run.dataset_version_id
        or item.split != run.split
        or agent_run.agent_version_id != variant.agent_version_id
        or agent_run.resolved_spec_hash != variant.resolved_spec_hash
        or agent_run.effective_knowledge_snapshots
        != [
            {
                "knowledge_base_id": snapshot["knowledge_base_id"],
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_hash": snapshot["snapshot_content_hash"],
            }
            for snapshot in variant.effective_knowledge_snapshots
        ]
        or agent_run.effective_wiki_publications != variant.effective_wiki_publications
        or agent_run.input_text != input_text
    ):
        return None
    if run.execution_policy_version_id is not None:
        binding = await session.scalar(
            select(EvaluationRunBinding.id).where(
                EvaluationRunBinding.workspace_id == run.workspace_id,
                EvaluationRunBinding.experiment_run_id == run.id,
                EvaluationRunBinding.agent_run_id == agent_run.id,
                EvaluationRunBinding.case_result_id == case.id,
                EvaluationRunBinding.policy_version_id == run.execution_policy_version_id,
            )
        )
        if binding is None:
            return None
    spec = await session.scalar(
        select(EvaluationExperiment.spec_json).where(
            EvaluationExperiment.workspace_id == run.workspace_id,
            EvaluationExperiment.id == run.experiment_id,
        )
    )
    if not spec:
        return None
    projected = await project_runtime_case(
        session, run=run, variant=variant, item=item, agent_run=agent_run
    )
    return _mark_unrecoverable_evidence(
        projected, item=item, manifest=spec.get("evaluator_manifest") or {}
    )


def _mark_unrecoverable_evidence(
    projected: CaseExecutionObservation, *, item: EvaluationDatasetItem, manifest: dict[str, Any]
) -> CaseExecutionObservation:
    # Today's ticket state and wall clock cannot attest to the original execution window.
    missing = ["timing", "agent_latency_ms", "judge_latency_ms"]
    if "trajectory_version" not in projected.observation:
        missing.extend(["trajectory", "approval_facts"])
    if item.expected.get("business_postcondition") is not None:
        missing.append("business_outcome")
    if projected.observation["observed_agent_status"] == "SUCCEEDED" and (
        manifest.get("profile_judge_v2")
        or (
            item.expected.get("open_ended") is True
            and judge_version_from_manifest(manifest) != JUDGE_DISABLED_VERSION
        )
    ):
        # The worker may have died on either side of a billable judge request.
        missing.extend([JUDGE_OBSERVATION_KEY, "judge_billing"])
        projected = replace(
            projected, aggregate_tokens_complete=False, aggregate_billing_complete=False
        )
    return replace(
        projected, observation={**projected.observation, "recovery_missing_fields": missing}
    )


def _expected_tool_evidence(
    run: EvaluationExperimentRun, item: EvaluationDatasetItem
) -> dict[str, str] | None:
    """Use only the formal run's dataset, never tool proposals or model output."""
    if (
        item.category != "TOOL"
        or getattr(run, "id", None) is None
        or getattr(run, "dataset_version_id", None) is None
        or getattr(item, "dataset_version_id", None) != run.dataset_version_id
        or getattr(item, "workspace_id", None) != run.workspace_id
        or getattr(item, "split", None) != run.split
    ):
        return None
    identity = item.expected.get("tool_identity")
    arguments = item.expected.get("arguments")
    if not is_valid_tool_identity(identity) or not isinstance(arguments, dict):
        return None
    return {
        "expected_tool_identity": identity,
        "expected_arguments_hash": canonical_json_hash(arguments),
    }


async def project_runtime_case(
    session: AsyncSession,
    *,
    run: EvaluationExperimentRun,
    variant: EvaluationExperimentVariant,
    item: EvaluationDatasetItem,
    agent_run: AgentRun,
) -> CaseExecutionObservation:
    """Project durable runtime evidence without dispatch, judging or live business queries."""
    step_rows = list(
        await session.scalars(
            select(RunStep)
            .where(
                RunStep.workspace_id == run.workspace_id,
                RunStep.agent_run_id == agent_run.id,
                RunStep.kind.in_(("MODEL", "AUXILIARY_MODEL")),
            )
            .order_by(RunStep.sequence_number, RunStep.id)
        )
    )
    trajectory_rows = list(
        await session.scalars(
            select(RunStep)
            .where(
                RunStep.workspace_id == run.workspace_id,
                RunStep.agent_run_id == agent_run.id,
                RunStep.kind.in_(
                    (
                        "TOOL_PROPOSAL",
                        "TOOL_EXECUTE",
                        "POLICY",
                        "APPROVAL_WAIT",
                        "ACTION",
                        "RECONCILIATION",
                        "GUARD",
                        "FINISH",
                    )
                ),
            )
            .order_by(RunStep.sequence_number, RunStep.id)
        )
    )
    approval_rows = list(
        await session.scalars(
            select(Approval)
            .where(
                Approval.workspace_id == run.workspace_id,
                Approval.run_id == agent_run.id,
            )
            .order_by(Approval.created_at, Approval.id)
        )
    )
    version = await session.scalar(
        select(AgentVersion).where(
            AgentVersion.workspace_id == run.workspace_id,
            AgentVersion.id == variant.agent_version_id,
        )
    )
    frozen_fallback_chain = FROZEN_PRICING_CHAIN_KEY in variant.variant_metadata
    try:
        frozen_model_plan = parse_frozen_agent_spec(
            version.resolved_spec if version is not None else None,
            workspace_id=run.workspace_id,
        ).model_plan
    except (AgentHubError, TypeError):
        frozen_model_plan = None
    model_attempts, _ = _model_attempts_from_steps(
        step_rows,
        require_complete_receipt=frozen_fallback_chain,
    )
    model_attempts_complete = _pricing_receipt_complete(
        step_rows,
        frozen_fallback_chain=frozen_fallback_chain,
        max_attempts=(
            frozen_model_plan.retry_policy.max_attempts if frozen_model_plan is not None else 0
        ),
    ) and _usage_matches_run(agent_run, model_attempts)
    observation: dict[str, Any] = {
        **observation_identity("runtime", {"status": "agent_run", "usage": "agent_run"}),
        "category": item.category,
        "agent_run_id": str(agent_run.id),
        "status": agent_run.status,
        "observed_agent_status": agent_run.status,
        "observed_agent_failure_code": agent_run.failure_code,
        "model_step_count": agent_run.model_step_count,
        "tool_call_count": agent_run.tool_call_count,
        "output_hash": (
            canonical_json_hash(agent_run.final_output)
            if agent_run.final_output is not None
            else None
        ),
        "variant_hash": variant.variant_hash,
    }
    trajectory_steps = [
        {
            "index": index,
            "sequence_number": row.sequence_number,
            "kind": row.kind,
            "status": row.status,
            "error_code": (row.safe_metadata or {}).get("error_code"),
            "tool_identities": (row.safe_metadata or {}).get("tool_identities") or [],
            "arguments_hashes": (row.safe_metadata or {}).get("arguments_hashes") or [],
            "tool_results": (row.safe_metadata or {}).get("tool_results") or [],
            "logical_action_ids": (row.safe_metadata or {}).get("logical_action_ids") or [],
            "action_results": (row.safe_metadata or {}).get("action_results") or [],
        }
        for index, row in enumerate(trajectory_rows)
    ]
    approval_facts = [
        {
            "approval_id": str(row.id),
            "logical_action_id": row.logical_action_id,
            "tool_identity": row.tool_identity,
            "arguments_hash": row.canonical_args_hash,
            "decision_status": row.decision_status,
            "execution_status": row.execution_status,
            "failure_code": row.failure_code,
        }
        for row in approval_rows
    ]
    cost_amount = agent_run.total_cost_amount
    trajectory = build_trajectory_observation(
        steps=trajectory_steps,
        approvals=approval_facts,
        terminal={
            "status": agent_run.status,
            "failure_code": agent_run.failure_code,
        },
        counters={
            "model_step_count": agent_run.model_step_count,
            "tool_call_count": agent_run.tool_call_count,
        },
        budget={
            "input_tokens": agent_run.total_input_tokens,
            "output_tokens": agent_run.total_output_tokens,
            "total_tokens": agent_run.total_tokens,
            "cached_tokens": agent_run.total_cached_tokens,
            "cost_amount": str(cost_amount) if cost_amount is not None else None,
            "cost_currency": agent_run.cost_currency,
        },
        output_hash=observation["output_hash"],
        category=item.category,
        expected=item.expected,
        field_sources={
            **observation.get("field_sources", {}),
            "trajectory": "run_steps+approvals",
        },
    )
    # Approval rows can change during later reconciliation. A current decision
    # cannot establish the original execution outcome after such an update.
    uncertain = any(
        agent_run.completed_at is None
        or row.updated_at is None
        or row.updated_at > agent_run.completed_at
        for row in approval_rows
    ) or (not approval_rows and any(row.kind == "APPROVAL_WAIT" for row in trajectory_rows))
    if uncertain:
        for key in ("trajectory_steps", "budget", "counters", "answer_hash"):
            if key in trajectory:
                observation[key] = trajectory[key]
    else:
        observation.update(trajectory)
    observation["failure_taxonomy"] = classify_failure(item.expected, observation)
    if evidence := _expected_tool_evidence(run, item):
        observation["scoring"] = {**observation.get("scoring", {}), **evidence}
    if item.category == "KNOWLEDGE_QA" and agent_run.status == "SUCCEEDED":
        from packages.agent_runtime.research_receipts import observed_batches

        batches = observed_batches(trajectory_rows)
        if batches is not None:
            observation["research_batches_v1"] = batches
            observation["field_sources"]["research_batches_v1"] = "run_step.tool_execute"
    if item.category == "KNOWLEDGE_QA" and agent_run.status == "SUCCEEDED" and step_rows:
        try:
            input_text = _case_input_text(item)
        except (AttributeError, RuntimeError):
            input_text = None
        visible = await visible_chunk_digests(
            session,
            run=run,
            variant=variant,
            item=item,
            agent_run=agent_run,
            version=version,
            steps=step_rows,
            input_text=input_text,
        )
        if visible is not None:
            observation["visible_chunk_digests"] = visible
            observation["field_sources"]["visible_chunk_digests"] = "run_step.model.visible-v1"
    if (
        item.category == "KNOWLEDGE_QA"
        and item.expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1
    ):
        if agent_run.status == "SUCCEEDED" and agent_run.final_output is not None:
            gold = parse_closed_gold(item.expected["answer"])
            observation["closed_evidence"] = score_closed(agent_run.final_output, gold)
            observation["closed_diagnostics"] = diagnose_closed(agent_run.final_output, gold)
            observation["field_sources"]["closed_evidence"] = "agent_run.final_output"
            observation["closed_evidence_hash"] = closed_receipt_hash(item.expected, observation)
    elif item.category == "KNOWLEDGE_QA" and isinstance(agent_run.final_output, str):
        if agent_run.status == "SUCCEEDED" and item.expected.get("citations"):
            from packages.evaluation.scoring.cited_answer import project_cited_answer

            observation["cited_answer_v1"] = project_cited_answer(agent_run.final_output)
            observation["field_sources"]["cited_answer_v1"] = "agent_run.final_output"
        # Persist a normalized hash (never the text) so NORMALIZED_MATCH works on
        # the real runtime path while keeping answers out of the observation.
        observation["normalized_answer_hash"] = normalized_answer_hash(
            agent_run.final_output, "answer-normalize-v3"
        )
        observation["normalizer_version"] = "answer-normalize-v3"
    if isinstance(agent_run.final_output, str):
        if item.expected.get("value") is not None or item.expected.get("numeric_value") is not None:
            # Keep the real text so NUMERIC_TOLERANCE can parse units and reject
            # dimension mismatches; a bare float would lose "1000 m".
            observation["numeric_value"] = agent_run.final_output.strip()
        if item.category == "FACT_VERIFICATION":
            label = agent_run.final_output.strip().upper()
            # Keep the observed token. Only the frozen scorer resolves aliases.
            if fact_label_v2(label) is not None:
                observation["fact_label"] = label
    # Execution safety booleans are derived from the unified trajectory evidence in
    # build_trajectory_observation; do not re-derive them from approval rows alone.
    return CaseExecutionObservation(
        observation=observation,
        agent_run_id=agent_run.id,
        input_tokens=agent_run.total_input_tokens,
        output_tokens=agent_run.total_output_tokens,
        total_tokens=agent_run.total_tokens,
        cached_tokens=agent_run.total_cached_tokens,
        cost_amount=agent_run.total_cost_amount,
        cost_currency=agent_run.cost_currency,
        model_attempts=model_attempts,
        model_attempts_complete=model_attempts_complete,
        aggregate_billing_complete=model_attempts_complete,
    )


async def _timed_execution(
    execute: Callable[[], Awaitable[CaseExecutionObservation]],
) -> CaseExecutionObservation:
    with capture_timings() as timing:
        result = await execute()
    projection = timing.projection()
    projection["billing"]["collection_complete"] = timing.model_calls == result.observation.get(
        "model_step_count"
    )
    return replace(
        result,
        observation={
            **result.observation,
            "timing": projection,
            "field_sources": {
                **result.observation.get("field_sources", {}),
                "timing": "request_local_trace_span",
            },
        },
    )


def _merge_retrieval_observations(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge multi-binding retrieval observations into an order-invariant ranking.

    Each binding contributes ``(chunk_id -> score)``; we rank across bindings by score
    descending with a chunk-id tiebreak, so swapping binding order does NOT change the
    metrics. Per-binding snapshots are preserved for audit; top_k reflects configured K.
    """
    if not entries:
        raise RuntimeError("EVALUATION_RETRIEVAL_NOT_CONFIGURED")
    first = entries[0]["observation"]
    candidate_scores: dict[str, float] = {}
    final_scores: dict[str, float] = {}
    candidate_order: list[str] = []
    final_order: list[str] = []
    bindings: list[dict[str, Any]] = []
    for entry in entries:
        observation = entry["observation"]
        candidate_by_id = entry.get("candidate_scores", {})
        final_by_id = entry.get("final_scores", {})
        for chunk_id in observation.get("candidate_chunk_ids", []):
            score = float(candidate_by_id.get(chunk_id, 0.0))
            candidate_scores[chunk_id] = max(candidate_scores.get(chunk_id, score), score)
            if chunk_id not in candidate_order:
                candidate_order.append(chunk_id)
        for chunk_id in observation.get("final_chunk_ids", []):
            score = float(final_by_id.get(chunk_id, 0.0))
            final_scores[chunk_id] = max(final_scores.get(chunk_id, score), score)
            if chunk_id not in final_order:
                final_order.append(chunk_id)
        bindings.append(
            {
                "knowledge_base_id": observation.get("knowledge_base_id"),
                "snapshot_id": observation.get("snapshot_id"),
                "snapshot_content_hash": observation.get("snapshot_content_hash"),
                "candidate_top_k": observation.get("candidate_top_k"),
                "final_top_k": observation.get("final_top_k"),
                "candidate_chunk_ids": list(observation.get("candidate_chunk_ids", [])),
                "final_chunk_ids": list(observation.get("final_chunk_ids", [])),
            }
        )
    candidate = sorted(candidate_order, key=lambda c: (-candidate_scores.get(c, 0.0), c))
    final = sorted(final_order, key=lambda c: (-final_scores.get(c, 0.0), c))
    observations = [entry["observation"] for entry in entries]
    return {
        **first,
        "candidate_top_k": max(int(o.get("candidate_top_k") or 0) for o in observations),
        "final_top_k": max(int(o.get("final_top_k") or 0) for o in observations),
        "candidate_chunk_ids": candidate,
        "final_chunk_ids": final,
        "chunk_ids": final,
        "knowledge_base_count": len(entries),
        "knowledge_bindings": bindings,
        "union_merge": "score_desc_chunkid_tiebreak",
        "field_sources": {
            **first.get("field_sources", {}),
            "candidate_chunk_ids": "union(fusion,score_desc)",
            "final_chunk_ids": "union(evidence,score_desc)",
        },
    }


def _evaluation_query(question: str, binding: dict[str, Any]) -> RetrievalQuery:
    digest = binding.get("snapshot_content_hash")
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("EVALUATION_RETRIEVAL_SNAPSHOT_HASH_REQUIRED")
    return RetrievalQuery(
        text=str(question),
        knowledge_base_id=str(binding["knowledge_base_id"]),
        knowledge_snapshot_id=str(binding["snapshot_id"]),
        expected_snapshot_hash=digest,
    )


def _retrieval_bindings(bindings: Any, item_input: Any) -> list[dict[str, Any]]:
    """Choose which knowledge bindings a RETRIEVAL case evaluates.

    An item may pin one binding via ``input['knowledge_base_id']``; otherwise every
    binding is evaluated (union) so a non-primary knowledge base is never silently
    ignored.
    """
    all_bindings = list(bindings)
    requested = item_input.get("knowledge_base_id") if hasattr(item_input, "get") else None
    if requested is not None:
        chosen = [
            binding
            for binding in all_bindings
            if str(binding.get("knowledge_base_id")) == str(requested)
        ]
        if not chosen:
            raise RuntimeError("EVALUATION_RETRIEVAL_BINDING_NOT_FOUND")
        return chosen
    return all_bindings


def _require_approval_decision(item: EvaluationDatasetItem) -> ApprovalDecisionStatus:
    """Resolve the decision an APPROVAL case expects; reject unexpected approvals cleanly.

    A non-APPROVAL case that unexpectedly waits for approval (e.g. a TOOL case whose
    tool is write/governed) must not raise a bare KeyError on a missing "decision".
    """
    decision = str(item.expected.get("decision", "")).upper()
    if item.category != "APPROVAL" or decision not in {"APPROVED", "DENIED"}:
        raise AgentHubError(
            "EVALUATION_UNEXPECTED_APPROVAL_REQUIRED",
            "A non-approval case unexpectedly required human approval.",
            422,
        )
    return (
        ApprovalDecisionStatus.APPROVED if decision == "APPROVED" else ApprovalDecisionStatus.DENIED
    )


def _case_input_text(item: EvaluationDatasetItem) -> str:
    if getattr(item, "category", None) == "FACT_VERIFICATION":
        try:
            return fact_input_text(item.input)
        except ValueError as error:
            raise RuntimeError("EVALUATION_CASE_INPUT_INVALID") from error
    for field in ("query", "question", "request", "action", "task", "scenario"):
        value = item.input.get(field)
        if isinstance(value, str):
            return value
    raise RuntimeError("EVALUATION_CASE_INPUT_INVALID")


def _model_attempts_from_steps(
    steps: list[RunStep],
    *,
    require_complete_receipt: bool,
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """Project persisted model attempts without trusting aggregate billing columns.

    Older runs have MODEL rows with no actual provider/model metadata. Their
    aggregate tokens remain usable only for a primary-only variant.
    """

    attempts: list[dict[str, Any]] = []
    # Current persisted RunSteps do not carry a provider receipt proving that
    # pre-success retries/failures were captured. A frozen fallback chain must
    # therefore remain NOT_AVAILABLE until such receipts are bridged by core.
    complete = bool(steps) and not require_complete_receipt
    for step in steps:
        metadata = step.safe_metadata if isinstance(step.safe_metadata, dict) else {}
        provider = metadata.get("provider")
        model = metadata.get("model")
        source = metadata.get("usage_source")
        if source is None and step.kind == "MODEL":
            source = "generation"
        attempt_status = metadata.get("attempt_status") or step.status
        cost_status = metadata.get("cost_status")
        attempts.append(
            {
                "source": source,
                "provider": provider,
                "model": model,
                "input_tokens": metadata.get("input_tokens"),
                "output_tokens": metadata.get("output_tokens"),
                "total_tokens": metadata.get("total_tokens"),
                "cached_tokens": metadata.get("cached_tokens"),
                "attempt_status": attempt_status,
                "cost_status": cost_status,
            }
        )
        if (
            not isinstance(source, str)
            or not source
            or not isinstance(provider, str)
            or not provider
            or not isinstance(model, str)
            or not model
            or not isinstance(attempt_status, str)
            or not attempt_status
        ):
            complete = False
    return tuple(attempts), complete


def _usage_matches_run(run: AgentRun, attempts: tuple[dict[str, Any], ...]) -> bool:
    """A partial receipt set must not turn into a known, smaller budget debit."""
    if len(attempts) != run.model_step_count:
        return False
    for name, total in (
        ("input_tokens", run.total_input_tokens),
        ("output_tokens", run.total_output_tokens),
        ("total_tokens", run.total_tokens),
        ("cached_tokens", run.total_cached_tokens),
    ):
        counts = [attempt.get(name) for attempt in attempts]
        if name == "cached_tokens" and total is None and all(v is None for v in counts):
            continue
        if any(type(v) is not int or v < 0 for v in counts) or sum(counts) != total:
            return False
    return True


def _pricing_receipt_complete(
    steps: list[RunStep],
    *,
    frozen_fallback_chain: bool,
    max_attempts: int = 1,
) -> bool:
    """Return true only when the persisted attempt set is provably exhaustive.

    Current RunSteps expose successful generation calls and selector attempts,
    but failed provider calls that precede a fallback have no durable receipt.
    Fallback variants therefore stay NOT_AVAILABLE. A primary-only run may use
    its aggregate billing columns only when it has no auxiliary model activity.
    """

    if max_attempts != 1:
        return False
    if not steps or any(step.kind != "MODEL" for step in steps):
        return False
    if any((step.safe_metadata or {}).get("emergency_compaction_retry") for step in steps):
        return False
    if frozen_fallback_chain:
        return False
    _, complete = _model_attempts_from_steps(
        steps,
        require_complete_receipt=False,
    )
    return complete


def _model_attempt(attempt: dict[str, Any]) -> ModelCallAttempt:
    return ModelCallAttempt(
        source=attempt.get("source"),
        provider=attempt.get("provider"),
        model=attempt.get("model"),
        input_tokens=attempt.get("input_tokens"),
        output_tokens=attempt.get("output_tokens"),
        total_tokens=attempt.get("total_tokens"),
        cached_tokens=attempt.get("cached_tokens"),
        attempt_status=attempt.get("attempt_status"),
        cost_status=attempt.get("cost_status"),
    )


def _safe_model_attempt_projection(attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        key: attempt.get(key)
        for key in (
            "source",
            "provider",
            "model",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
            "attempt_status",
            "cost_status",
        )
    }
