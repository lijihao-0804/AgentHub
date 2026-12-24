"""Read the caller's native Experiment B projection without loading ORM relationships."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import Text, and_, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun
from packages.control_plane.rbac import EVALUATION_READ
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.closed_report import _eligible_arms, _eligible_run, closed_report
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_receipt_hash
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationExperiment as Experiment,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentVariant as Arm,
)
from packages.evaluation.paired_order import frozen_case_order
from packages.evaluation.policy.models import EvaluationRunBinding as Binding
from packages.evaluation.reproducibility import experiment_spec_hash, frozen_closed_evidence_version


def _arms(run):
    # Recheck the stored owner and run binding. Never filter individual arms
    # by label: a third arm must invalidate the comparison.
    return (
        select(
            Arm.id,
            Arm.workspace_id,
            Arm.experiment_id,
            Arm.label,
            Arm.ordinal,
            Arm.agent_version_id,
            Arm.resolved_spec_hash,
            Arm.variant_hash,
            Arm.variant_metadata,
            Experiment.spec_json,
            Run.budget_policy["case_order"].as_string().label("run_order"),
            Experiment.budget_policy["case_order"].as_string().label("experiment_order"),
        )
        .select_from(Run)
        .join(
            Experiment,
            and_(Experiment.workspace_id == Run.workspace_id, Experiment.id == Run.experiment_id),
        )
        .join(
            Arm, and_(Arm.workspace_id == Run.workspace_id, Arm.experiment_id == Run.experiment_id)
        )
        .where(
            Run.id == run.id,
            Run.workspace_id == run.workspace_id,
            Run.created_by == run.created_by,
            Run.status == run.status,
            Run.external_execution.is_(None),
            Run.external_request_id.is_(None),
            Run.experiment_id == run.experiment_id,
            Run.dataset_version_id == run.dataset_version_id,
            Run.split == run.split,
            Run.purpose == run.purpose,
            Run.repetitions == 3,
            Run.execution_policy_version_id == run.execution_policy_version_id,
            Run.experiment_spec_hash == run.experiment_spec_hash,
            Run.dataset_hash == run.dataset_hash,
            Experiment.created_by == Run.created_by,
            Experiment.status == "READY",
            Experiment.spec_hash == Run.experiment_spec_hash,
            Experiment.dataset_version_id == Run.dataset_version_id,
            Experiment.dataset_content_hash == Run.dataset_hash,
            Experiment.execution_policy_version_id == Run.execution_policy_version_id,
            Experiment.split == Run.split,
            Experiment.purpose == Run.purpose,
            Experiment.repetitions == Run.repetitions,
        )
        .order_by(Arm.ordinal)
        .limit(3)
    )


def _policy_hash(run, arms):
    if not _eligible_arms(run, arms):
        return None
    spec = arms[0].spec_json
    if frozen_closed_evidence_version(spec["evaluator_manifest"]) != CLOSED_EVIDENCE_V1:
        return None
    policy = spec["runtime"]["execution_policy"]
    order = frozen_case_order(spec["runtime"].get("budget_policy"))
    if (
        experiment_spec_hash(spec) != run.experiment_spec_hash
        or order != frozen_case_order(run.budget_policy)
        or order != arms[0].run_order
        or order != arms[0].experiment_order
        or spec["dataset"]["version_id"] != str(run.dataset_version_id)
        or spec["dataset"]["content_hash"] != run.dataset_hash
        or spec["repetitions"] != 3
        or spec["split"] != run.split
        or spec["purpose"] != run.purpose
        or policy["version_id"] != str(run.execution_policy_version_id)
        or policy["mode"] != "READ_ONLY"
        or len(spec["variants"]) != 2
    ):
        return None
    for arm, frozen in zip(arms, spec["variants"], strict=True):
        if (
            frozen["agent_version_id"] != str(arm.agent_version_id)
            or frozen["label"] != arm.label
            or frozen["ordinal"] != arm.ordinal
            or frozen["resolved_spec_hash"] != arm.resolved_spec_hash
            or frozen["variant_hash"] != arm.variant_hash
            or frozen["variant_metadata"] != arm.variant_metadata
        ):
            return None
    return policy["policy_hash"]


def _cases(run, policy_hash):
    # For a text scalar PostgreSQL to_json emits the canonical quoted string,
    # including escapes. Hash in PG so no AgentRun text crosses the connection.
    output = cast(func.to_json(AgentRun.final_output), Text)
    digest = func.encode(func.sha256(func.convert_to(output, "UTF8")), "hex")
    return (
        select(
            Case.id,
            Case.workspace_id,
            Case.experiment_run_id,
            Case.experiment_variant_id,
            Case.dataset_item_id,
            Case.repetition_index,
            Case.case_execution_key,
            Case.status,
            Case.failure_code,
            Case.agent_run_id,
            Case.observed_agent_status,
            Case.observed_agent_failure_code,
            Case.observation,
            Case.latency_ms,
            Case.input_tokens,
            Case.output_tokens,
            Case.total_tokens,
            Case.cached_tokens,
            Case.cost_amount,
            Case.cost_currency,
            AgentRun.id.label("verified_id"),
            AgentRun.status.label("agent_status"),
            AgentRun.failure_code.label("agent_failure_code"),
            AgentRun.model_step_count.label("agent_model_step_count"),
            AgentRun.total_input_tokens.label("agent_total_input_tokens"),
            AgentRun.total_output_tokens.label("agent_total_output_tokens"),
            AgentRun.total_tokens.label("agent_total_tokens"),
            AgentRun.total_cached_tokens.label("agent_total_cached_tokens"),
            digest.label("output_digest"),
        )
        .select_from(Case)
        .outerjoin(
            Arm,
            and_(
                Arm.id == Case.experiment_variant_id,
                Arm.workspace_id == Case.workspace_id,
                Arm.experiment_id == run.experiment_id,
            ),
        )
        .outerjoin(
            Binding,
            and_(
                Binding.workspace_id == Case.workspace_id,
                Binding.experiment_run_id == Case.experiment_run_id,
                Binding.case_result_id == Case.id,
                Binding.agent_run_id == Case.agent_run_id,
                Binding.principal_id == run.created_by,
                Binding.origin == "EVALUATION",
                Binding.policy_version_id == run.execution_policy_version_id,
                Binding.policy_hash == policy_hash,
            ),
        )
        .outerjoin(
            AgentRun,
            and_(
                AgentRun.id == Binding.agent_run_id,
                AgentRun.workspace_id == Case.workspace_id,
                AgentRun.created_by == run.created_by,
                AgentRun.is_evaluation.is_(True),
                AgentRun.agent_version_id == Arm.agent_version_id,
                AgentRun.resolved_spec_hash == Arm.resolved_spec_hash,
            ),
        )
        .where(Case.workspace_id == run.workspace_id, Case.experiment_run_id == run.id)
    )


def _verified(case, item):
    obs = case.observation
    if case.agent_run_id != case.verified_id:
        return False
    if case.agent_run_id is None:
        return case.status in ("FAILED", "CANCELLED") and not obs.get("closed_evidence")
    if case.agent_status not in ("SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_ATTENTION"):
        return False
    if case.observed_agent_status is not None and case.observed_agent_status != case.agent_status:
        return False
    if obs.get("output_hash") != case.output_digest:
        return False
    if case.status != "SUCCEEDED" or case.agent_status != "SUCCEEDED":
        return "closed_evidence" not in obs
    return (
        case.output_digest is not None
        and case.failure_code is None
        and case.observed_agent_failure_code is None
        and case.agent_failure_code is None
        and obs.get("answer_hash") == case.output_digest
        and obs.get("status") == obs.get("observed_agent_status") == "SUCCEEDED"
        and obs.get("terminal_status", "SUCCEEDED") == "SUCCEEDED"
        and obs.get("observed_agent_failure_code") is None
        and obs.get("category") == "KNOWLEDGE_QA"
        and isinstance(obs.get("closed_evidence"), dict)
        and obs.get("closed_evidence_hash") == closed_receipt_hash(item.expected, obs)
    )


def _summarize(run, arms, items, cases):
    by_id = {item.id: item for item in items}
    if not all(_verified(case, by_id[case.dataset_item_id]) for case in cases):
        return None
    return closed_report(
        workspace_id=run.workspace_id,
        user_id=run.created_by,
        run=run,
        arms=arms,
        items=items,
        cases=cases,
    )


async def read_closed_report(
    session: AsyncSession, *, context: WorkspaceExecutionContext, run: Run
) -> dict | None:
    """Use the authenticated workspace context and an already authorized V3 run."""
    try:
        if (
            EVALUATION_READ not in context.permissions
            or not _eligible_run(run, context.workspace_id, context.user_id)
            or not isinstance(run.execution_policy_version_id, UUID)
        ):
            return None
        # Never move a Session, attached instance or lazy column into the worker thread.
        order = frozen_case_order(run.budget_policy)
        snapshot = SimpleNamespace(
            budget_policy={"case_order": order} if order else {},
            **{
                name: getattr(run, name)
                for name in (
                    "id",
                    "workspace_id",
                    "created_by",
                    "experiment_id",
                    "dataset_version_id",
                    "execution_policy_version_id",
                    "experiment_spec_hash",
                    "dataset_hash",
                    "status",
                    "split",
                    "purpose",
                    "repetitions",
                    "external_execution",
                    "external_request_id",
                )
            },
        )
        with session.no_autoflush:
            arms = (await session.execute(_arms(snapshot))).all()
            policy_hash = _policy_hash(snapshot, arms)
            if not policy_hash:
                return None
            # The frozen expectation verifies the receipt and supplies decision
            # denominators. Do not fetch prompts, expose answers, or rescore.
            items = (
                await session.execute(
                    select(
                        Item.id,
                        Item.workspace_id,
                        Item.dataset_version_id,
                        Item.split,
                        Item.category,
                        Item.source_provenance,
                        Item.expected,
                    ).where(
                        Item.workspace_id == snapshot.workspace_id,
                        Item.dataset_version_id == snapshot.dataset_version_id,
                        Item.split == snapshot.split,
                    )
                )
            ).all()
            if not items or any(
                item.expected["scoring_strategy"] != CLOSED_EVIDENCE_V1 for item in items
            ):
                return None
            cases = (await session.execute(_cases(snapshot, policy_hash))).all()
        return await asyncio.to_thread(_summarize, snapshot, arms, items, cases)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None
