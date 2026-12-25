"""Queue a paired synthetic business trial. Caller owns commit and simulator injection."""

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import fields
from re import fullmatch
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import WorkspaceSession, bind_workspace_session, workspace_scope
from packages.evaluation.case_budget_pricing import FrozenProviderRoute
from packages.evaluation.datasets import (
    EvaluationDatasetService,
    dataset_content_hash,
    validate_dataset_items,
)
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.environments.business import (
    ACTIONS,
    EDUCATION,
    REFUND,
    RESEARCH,
    answer_choices,
    evidence_choices,
    validate_task,
)
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.tool_trial_budget import PRICED_MODEL
from packages.model_gateway.contracts import ModelCapabilities, ModelRequest
from packages.model_gateway.provider_policy import resolve_options
from packages.model_gateway.repositories import ProviderRoute
from scripts.eval4_experiment import _GRANTS, _STABLE_MODEL_FIELDS
from scripts.eval41_release import ReviewedTrial

_SOURCE = "eval41-business"
_TRIAL_REFS = frozenset({REFUND, EDUCATION, RESEARCH})


def _validate_assertions(data: dict, expected: dict) -> None:
    assertions = expected["assertions"]
    sequence = assertions.get("sequence")
    turns = data["max_turns"]
    needs_evidence = data["environment_ref"] != REFUND
    fields = {"sequence", "min_turns", "effect_count"}
    if needs_evidence:
        fields.update({"evidence", "answers"})
    if (
        set(expected) != {"assertions"}
        or set(assertions) != fields
        or type(sequence) is not list
        or len(sequence) != turns
        or any(type(action) is not str or action not in ACTIONS for action in sequence)
        or type(assertions["min_turns"]) is not int
        or assertions["min_turns"] != turns
        or type(assertions["effect_count"]) is not int
        or assertions["effect_count"] != sequence.count("execute")
        or assertions["effect_count"] > 1
    ):
        raise ValueError("Invalid trial assertions.")
    if needs_evidence:
        evidence_choices(data["simulator"]["world"]["events"], assertions["evidence"])
        answer_choices(assertions["answers"])


def _trial_items(items: Sequence[Mapping[str, Any]], *, split: str = "DEV") -> list[dict]:
    """Snapshot trial_item rows before the first await, including nested messages."""
    rows = validate_dataset_items(deepcopy(items))
    for row in rows:
        if row["split"] != split or row["category"] != "INTERACTIVE":
            raise ValueError("Trial rows must be interactive and match the requested split.")
        data = row["input"]
        ref = data["environment_ref"]
        if ref not in _TRIAL_REFS or row["tags"] != ["synthetic", ref]:
            raise ValueError("Unsupported trial environment or mismatched tags.")
        validate_task(data)
        _validate_assertions(data, row["expected"])
        messages = [data["task"], *data["simulator"]["scripted_messages"]]
        key = row["case_key"]
        source = row["source_provenance"]
        prompt_hash = canonical_json_hash([normalized_identity(m) for m in messages])
        if (
            source["source_kind"] != _SOURCE
            or any(source.get(k) != key for k in ("source_id", "family_id", "source_group_id"))
            or source.get("family_hash") != canonical_json_hash(normalized_identity(key))
            or source.get("prompt_hash") != prompt_hash
        ):
            raise ValueError("Trial provenance does not match the case and its turns.")
    return rows


def _reviewed_prompts(
    review: ReviewedTrial,
    items: Sequence[Mapping[str, Any]],
    *,
    split: str,
    repetitions: int,
    method_hash: str,
    build_sha: str,
) -> dict[str, str]:
    if (
        type(review) is not ReviewedTrial
        or type(review.split) is not str
        or review.split != split
        or type(review.repetitions) is not int
        or review.repetitions != repetitions
        or type(review.build_sha) is not str
        or review.build_sha != build_sha
        or type(review.method_hash) is not str
        or review.method_hash != method_hash
        or type(review.review_hash) is not str
        or type(review.expected_rows_hash) is not str
        or review.expected_rows_hash != canonical_json_hash(items)
        or type(review.prompt_by_arm) is not dict
        or set(review.prompt_by_arm) != {"baseline", "candidate"}
        or any(type(p) is not str or not p.strip() for p in review.prompt_by_arm.values())
    ):
        raise ValueError("Trial request does not match a frozen review.")
    # A frozen dataclass still contains a mutable prompt mapping.
    return dict(review.prompt_by_arm)


def _model_route(version: AgentVersion, *, prompt: str | None = None) -> tuple:
    spec = verified_agent_spec(version)
    plan = spec.model_plan
    runtime = spec.runtime
    memory = runtime["memory"]
    if (
        version.resolved_spec.get("tools") != []
        or spec.knowledge_bindings
        or spec.wiki_binding is not None
        or spec.worker_model_plan is not None
        or spec.memory_extractor is not None
        or memory["thread_history_search"]
        or memory["long_term_memory"]
        or any(
            runtime.get(k)
            for k in (
                "working_state_enabled",
                "tool_output_offload",
                "subagents",
                "research_subagents",
            )
        )
        or (runtime.get("summary_policy") or {}).get("enabled")
        or plan.fallbacks
        or plan.retry_policy.max_attempts != 1
        or plan.primary.provider_egress is None
    ):
        raise ValueError("Trial arms require a single frozen model without tools or knowledge.")
    primary = plan.primary
    route = FrozenProviderRoute.from_provider_egress(
        provider=primary.provider, model=primary.model, provider_egress=primary.provider_egress
    )
    caps = primary.capabilities
    if prompt is not None:
        model = version.resolved_spec["model"]
        # Check the actual native wire policy offline, without resolving credentials.
        endpoint = ProviderRoute(primary.provider, primary.provider_egress.base_url)
        if (
            version.resolved_spec["prompt"].get("system_prompt") != prompt
            or spec.system_prompt != prompt
            or set(model) != _STABLE_MODEL_FIELDS
            or set(model["capabilities"]) - {field.name for field in fields(ModelCapabilities)}
            or model["retry_policy"] != {"max_attempts": 1}
            or primary.provider != "openai-compatible"
            or primary.model != PRICED_MODEL
            or type(model["temperature"]) not in (float, int)
            or primary.temperature != 0
            or primary.max_tokens != 512
            or caps.max_output_tokens != 512
            or caps.gateway_adapter != "native"
            or caps.reasoning_mode != "off"
            or caps.tool_calling
            or caps.streaming
            or caps.explicit_prompt_cache
            or (caps.context_metadata and caps.context_metadata.resolved_model != primary.model)
            or resolve_options(primary, endpoint, ModelRequest(messages=()), stream=False)
            != {"enable_thinking": False}
        ):
            raise ValueError("Trial version does not match the reviewed prompt or model policy.")
    return (
        route.identity,
        caps.gateway_adapter,
        caps.context_metadata and caps.context_metadata.deployment_id,
        primary.max_tokens,
        caps.max_context_tokens,
        caps.max_output_tokens,
        primary.timeout_seconds,
        runtime["max_steps"],
        runtime["max_cost_micro_usd"],
        canonical_json_hash(runtime["context_budget"]),
        (runtime.get("context_policy") or {}).get("input_limit_tokens"),
    )


async def _check_overlap(work: AsyncSession, workspace_id: UUID, rows: list[dict]) -> None:
    # eval4_experiment._check_overlap hard-codes the closed-paper source. Keep the
    # same lock and DEV rerun semantics, using the interactive compiler's namespace.
    await work.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{_SOURCE}:{workspace_id}"},
    )
    item = EvaluationDatasetItem
    source = item.source_provenance
    keys = [row["source_provenance"] for row in rows]
    overlap = select(item.id).where(
        item.workspace_id == workspace_id,
        source["source_kind"].astext == _SOURCE,
        or_(
            source["family_hash"].astext.in_([k["family_hash"] for k in keys]),
            source["prompt_hash"].astext.in_([k["prompt_hash"] for k in keys]),
        ),
    )
    if rows[0]["split"] == "DEV":
        overlap = overlap.where(item.split == "HOLDOUT")
    if await work.scalar(overlap.limit(1)) is not None:
        raise AgentHubError("EVAL4_PAPER_OVERLAP", "Trial overlaps a prior family or prompt.", 409)


async def _verify_exposure(work: AsyncSession, run: EvaluationExperimentRun) -> None:
    """Check the flushed native record, including stray exposures of the same dataset."""
    entry = EvaluationExperimentHoldoutExposure
    query = select(
        entry.dataset_version_id,
        entry.experiment_id,
        entry.experiment_run_id,
        entry.exposure_index,
        entry.purpose,
    ).where(
        entry.workspace_id == run.workspace_id,
        or_(
            entry.dataset_version_id == run.dataset_version_id,
            entry.experiment_id == run.experiment_id,
            entry.experiment_run_id == run.id,
        ),
    )
    expected = []
    if run.split == "HOLDOUT":
        expected.append((run.dataset_version_id, run.experiment_id, run.id, 1, run.purpose))
    if (await work.execute(query.limit(2))).all() != expected:
        raise ValueError("Trial exposure record mismatch.")


@asynccontextmanager
async def _publication(
    session: AsyncSession, context: WorkspaceExecutionContext
) -> AsyncIterator[tuple[AsyncSession, WorkspaceExecutionContext]]:
    workspace_id = UUID(context.workspace_id)
    with workspace_scope(context):
        if isinstance(session.sync_session, WorkspaceSession):
            await bind_workspace_session(session)
        await session.flush()
        conn = await session.connection()
        if (
            conn.dialect.name != "postgresql"
            or await conn.get_isolation_level() != "READ COMMITTED"
        ):
            raise ValueError("PostgreSQL READ COMMITTED is required.")
        # Native service commits release child savepoints only. A later failure
        # must unwind the entire publication even if the caller commits afterward.
        async with (
            conn.begin_nested(),
            AsyncSession(
                bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
            ) as work,
        ):
            access = await TenantService().get_workspace_access(
                work, principal=context.organization.principal, workspace_id=workspace_id
            )
            live = access.context
            permissions = live.permissions & context.permissions
            if (
                live.workspace_id != context.workspace_id
                or live.organization.organization_id != context.organization.organization_id
                or live.user_id != context.user_id
                or not _GRANTS.issubset(permissions)
            ):
                raise AgentHubError("FORBIDDEN", "Workspace access required.", 403)
            yield work, live.model_copy(update={"permissions": permissions})
            await work.commit()


async def create_trial_run(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    items: Sequence[Mapping[str, Any]],
    *,
    baseline_version_id: UUID,
    candidate_version_id: UUID,
    pricing_snapshot_id: UUID,
    method_hash: str,
    build_sha: str,
    split: str = "DEV",
    repetitions: int = 1,
    evidence_level: str = "CONTROLLED_SIMULATION",
    review: ReviewedTrial | None = None,
) -> UUID:
    """Publish scripts.eval41_trials.trial_item rows and queue a run without dispatch.

    PostgreSQL READ COMMITTED only. The caller commits the outer transaction and
    supplies the controlled driver. REAL_PROVIDER also requires a frozen review.
    Publication does not authorize dispatch or establish observed inference.
    """
    if not context.user_id or not _GRANTS.issubset(context.permissions):
        raise AgentHubError("FORBIDDEN", "Experiment management and execution required.", 403)
    if type(repetitions) is not int or not 1 <= repetitions <= 5:
        raise ValueError("Expected one to five repetitions.")
    if review is None:
        if split != "DEV" or evidence_level != "CONTROLLED_SIMULATION":
            raise ValueError("Unreviewed trials require controlled DEV simulation.")
    elif evidence_level != "REAL_PROVIDER" or (split, repetitions) not in (
        ("DEV", 1),
        ("HOLDOUT", 3),
    ):
        raise ValueError("Reviewed trials require REAL_PROVIDER and the frozen repetition count.")
    if not isinstance(method_hash, str) or not fullmatch("[0-9a-f]{64}", method_hash):
        raise ValueError("Expected a lowercase SHA-256 method digest.")
    if not isinstance(build_sha, str) or not fullmatch("[0-9a-f]{7,64}", build_sha):
        raise ValueError("Expected a build SHA.")
    if (
        not all(
            isinstance(i, UUID)
            for i in (baseline_version_id, candidate_version_id, pricing_snapshot_id)
        )
        or baseline_version_id == candidate_version_id
    ):
        raise ValueError("Trial arms must use distinct AgentVersions.")
    rows = _trial_items(items, split=split)
    prompts = {}
    if review is not None:
        prompts = _reviewed_prompts(
            review,
            items,
            split=split,
            repetitions=repetitions,
            method_hash=method_hash,
            build_sha=build_sha,
        )
        review.verify_rows(rows)
    purpose = "HOLDOUT_VALIDATION" if split == "HOLDOUT" else "DEVELOPMENT"
    budget = {"max_concurrency": 2, "case_timeout_seconds": 180}
    if split == "HOLDOUT":
        budget["holdout_max_exposures"] = 1
        # Freeze alternating priority in new three-repetition experiments.
        # The runner still records actual arrivals under concurrent execution.
        budget["case_order"] = PAIRED_WAVES_V1
    refs = {row["input"]["environment_ref"] for row in rows}
    expected_bindings = {ref: ENVIRONMENTS.binding(ref) for ref in refs}
    arms = (("baseline", baseline_version_id), ("candidate", candidate_version_id))
    async with _publication(session, context) as (work, verified):
        workspace_id = UUID(verified.workspace_id)
        service = ExperimentService()
        if review is not None:
            # verify_release_variants reads persisted bindings under the live permissions.
            service._require_read(verified)
        await _check_overlap(work, workspace_id, rows)
        routes = set()
        spec_hashes = {}
        for label, version_id in arms:
            version = await service._load_agent_version(work, workspace_id, version_id)
            routes.add(_model_route(version, prompt=prompts.get(label)))
            spec_hashes[label] = version.resolved_spec_hash
        if len(routes) != 1:
            raise ValueError("Trial arms require the same frozen route and limits.")
        name = f"{_SOURCE}-{split}-{canonical_json_hash(rows)}"
        datasets = EvaluationDatasetService()
        dataset = await datasets.create_dataset(work, context=verified, name=name)
        draft = await datasets.create_version(
            work, context=verified, dataset_id=dataset.id, items=rows
        )
        published = await datasets.publish_version(
            work, context=verified, dataset_id=dataset.id, version_id=draft.id, strict=True
        )
        policies = EvaluationPolicyService(work)
        sandbox = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
        policy = await policies.create_draft(
            workspace_id=workspace_id,
            created_by=UUID(verified.user_id),
            name=f"{_SOURCE}-{published.id}",
            **sandbox,
        )
        policy = await policies.publish(workspace_id=workspace_id, version_id=policy.id)
        experiment = await service.create_experiment(
            work,
            context=verified,
            name=name,
            description=None,
            dataset_version_id=published.id,
            split=split,
            purpose=purpose,
            repetitions=repetitions,
            evidence_level=evidence_level,
            budget_policy=dict(budget),
            execution_policy_version_id=policy.id,
        )
        if experiment.build_sha != build_sha:
            raise ValueError("Trial build identity mismatch.")
        variant_ids = []
        for ordinal, (label, version_id) in enumerate(arms):
            variant = await service.add_variant(
                work,
                context=verified,
                experiment_id=experiment.id,
                ordinal=ordinal,
                label=label,
                agent_version_id=version_id,
                pricing_snapshot_id=pricing_snapshot_id,
                variant_metadata={"method_hash": method_hash},
            )
            if review is not None:
                variant_ids.append(variant.id)
        frozen = await service.finalize_experiment(
            work, context=verified, experiment_id=experiment.id
        )
        spec = frozen.spec_json
        expected_policy = {
            "version_id": str(policy.id),
            "mode": sandbox["mode"],
            "policy_hash": policy_version_hash(sandbox),
        }
        bindings = spec["evaluator_manifest"].get("interactive_environments")
        if spec["runtime"]["execution_policy"] != expected_policy or bindings != expected_bindings:
            raise ValueError("Trial policy or environment binding mismatch.")
        run, exposure = await service.create_run(
            work, context=verified, experiment_id=frozen.id, commit=False
        )
        wrong_index = (
            (type(exposure) is not int or exposure != 1)
            if split == "HOLDOUT"
            else exposure is not None
        )
        if wrong_index or run.execution_policy_version_id != policy.id:
            raise ValueError("Unexpected trial exposure or execution policy.")
        if review is not None:
            if (
                run.status != "QUEUED"
                or run.workspace_id != workspace_id
                or run.experiment_id != experiment.id
                or frozen.holdout_exposure_index != exposure
                or run.dataset_version_id != published.id
                or run.dataset_hash != dataset_content_hash(rows)
                or run.git_commit != build_sha
                or run.split != split
                or run.purpose != purpose
                or run.repetitions != repetitions
                or run.evidence_level != evidence_level
                or canonical_json_hash(run.budget_policy) != canonical_json_hash(budget)
                or len(spec["variants"]) != 2
            ):
                raise ValueError("Queued trial differs from the reviewed experiment.")
            await _verify_exposure(work, run)
            # Native revalidation binds the full spec, current AgentVersions and prices.
            variants = await service.verify_release_variants(
                work, context=verified, run=run, variant_ids=tuple(variant_ids)
            )
            for ordinal, ((label, version_id), variant) in enumerate(
                zip(arms, variants, strict=True)
            ):
                if (
                    variant.ordinal != ordinal
                    or variant.label != label
                    or variant.agent_version_id != version_id
                    or variant.resolved_spec_hash != spec_hashes[label]
                    or variant.pricing_snapshot_id != pricing_snapshot_id
                    or variant.variant_metadata.get("method_hash") != method_hash
                ):
                    raise ValueError("Queued trial arm differs from the reviewed version.")
            if review.prompt_by_arm != prompts:
                raise ValueError("Trial prompts changed during publication.")
            review.verify_rows(rows)
        return run.id
