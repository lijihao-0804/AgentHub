"""M7-B experiment definition, reproducibility, and queued-run services."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import parse_frozen_agent_spec, verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_READ, EVALUATION_RUN
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation import execution_contract
from packages.evaluation import reproducibility as reproducibility_module
from packages.evaluation.build_identity import (
    BuildIdentityProvider,
    EnvironmentBuildIdentityProvider,
)
from packages.evaluation.cancellation import request_cancellation
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.datasets import validate_variant_metadata
from packages.evaluation.interactive_protocol import (
    INTERACTIVE_PROTOCOL_KEY,
    interactive_protocol_manifest,
)
from packages.evaluation.interactive_semantics import INTERACTIVE_V2_2_EVALUATOR_VERSION
from packages.evaluation.judge import (
    CLAIM_VERIFICATION_RUBRIC,
    REQUIRED_FACTS_RUBRIC,
    FrozenJudgeEnsemble,
    FrozenJudgeProfile,
)
from packages.evaluation.models import (
    EVIDENCE_LEVELS,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
    EvaluationEvidenceLevel,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentPurpose,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
    EvaluationExperimentStatus,
    EvaluationExperimentVariant,
    PricingSnapshot,
)
from packages.evaluation.pricing import (
    PricingChainError,
    build_frozen_pricing_chain,
    consume_fallback_pricing_request,
    frozen_budget_currency,
    load_pricing_snapshots,
    pricing_snapshot_ids_from_metadata,
    validate_frozen_pricing_chain,
)
from packages.evaluation.reproducibility import (
    EVALUATION_SCHEMA_VERSION,
    default_evaluator_manifest,
    experiment_spec_hash,
    frozen_closed_evidence_version,
    frozen_variant_projection,
    normalize_knowledge_snapshots,
    normalize_wiki_publications,
    variant_hash,
)
from packages.knowledge.models import KnowledgeSnapshot
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.wiki.models import WikiCompilation
from packages.wiki.service import WikiService


async def _split_has_closed_evidence(
    session: AsyncSession, workspace_id: UUID, dataset_version_id: UUID, split: str
) -> bool:
    """Project only existence, never the reference answer or any row from another split."""
    item = EvaluationDatasetItem
    matching = select(item.id).where(
        item.workspace_id == workspace_id,
        item.dataset_version_id == dataset_version_id,
        item.split == split,
        item.category == "KNOWLEDGE_QA",
        item.expected["scoring_strategy"].astext == CLOSED_EVIDENCE_V1,
    )
    return await session.scalar(select(matching.exists()))


async def _split_has_execution_contract(
    session: AsyncSession, workspace_id: UUID, dataset_version_id: UUID, split: str
) -> bool:
    """Select only a structural flag. Do not load task or reference contents."""
    item = EvaluationDatasetItem
    matching = select(item.id).where(
        item.workspace_id == workspace_id,
        item.dataset_version_id == dataset_version_id,
        item.split == split,
        item.category.in_(("TOOL", "MULTI_STEP", "INTERACTIVE")),
        item.expected["execution_contract"].astext.is_not(None),
    )
    return await session.scalar(select(matching.exists()))


async def verify_split_scorer_bindings(
    session: AsyncSession, experiment: EvaluationExperiment
) -> None:
    """Require the exact scorer for this split before exposure or live dispatch."""
    selected = await _split_has_closed_evidence(
        session, experiment.workspace_id, experiment.dataset_version_id, experiment.split
    )
    try:
        version = frozen_closed_evidence_version(experiment.spec_json.get("evaluator_manifest"))
        if version != (CLOSED_EVIDENCE_V1 if selected else None):
            raise ValueError
    except ValueError:
        raise AgentHubError(
            "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
            "The frozen closed evidence scorer does not match the selected split.",
            409,
        ) from None
    needs_outcomes = await _split_has_execution_contract(
        session, experiment.workspace_id, experiment.dataset_version_id, experiment.split
    )
    try:
        recorded = experiment.spec_json.get("evaluator_manifest")
        required = execution_contract.VERSION if needs_outcomes else None
        if execution_contract.frozen_execution_outcome_version(recorded) != required:
            raise ValueError
        if (
            execution_contract.frozen_execution_outcome_version(experiment.evaluator_manifest)
            != required
        ):
            raise ValueError
    except ValueError:
        raise AgentHubError(
            "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
            "The frozen execution evidence scorer does not match the selected split.",
            409,
        ) from None


async def _freeze_interactive(
    session,
    manifest,
    inputs,
    *,
    workspace_id,
    purpose,
    budget_policy,
    profile,
    pricing_id,
    seed,
    max_turns,
):
    from packages.evaluation.dynamic_simulator import KEY, freeze_simulator, validate_dynamic_input
    from packages.evaluation.environments import ENVIRONMENTS
    from packages.evaluation.environments.trial_release import consume_publication

    bindings = {}
    dynamic = []
    # create_experiment has already enforced HOLDOUT_VALIDATION -> HOLDOUT.
    sealed = purpose == "HOLDOUT_VALIDATION" and consume_publication(session, inputs)
    for value in inputs:
        ref = value.get("environment_ref")
        if not ENVIRONMENTS.supports(ref) or (
            ref != "support_customer"
            and ((purpose != "DEVELOPMENT" and not sealed) or "seed_open_ticket" in value)
        ):
            raise AgentHubError(
                "INTERACTIVE_ENVIRONMENT_INVALID",
                "Unsupported environment for this experiment.",
                422,
            )
        bindings[ref] = ENVIRONMENTS.binding(ref)
        mode = value["simulator"].get("mode", "scripted")
        if mode == "dynamic":
            dynamic.append(value)
        elif mode != "scripted":
            raise AgentHubError("INTERACTIVE_SIMULATOR_INVALID", "Unknown simulator mode.", 422)
    if bindings:
        manifest[INTERACTIVE_PROTOCOL_KEY] = interactive_protocol_manifest()
        manifest["interactive_environments"] = bindings
    if not dynamic and all(v is None for v in (profile, pricing_id, seed, max_turns)):
        return
    try:
        if (
            not dynamic
            or purpose != "DEVELOPMENT"
            or profile is None
            or pricing_id is None
            or any(
                (budget_policy or {}).get(k) is not None for k in ("max_tokens", "max_cost_amount")
            )
        ):
            raise ValueError
        for value in dynamic:
            validate_dynamic_input(value["simulator"], value["task"], max_turns)
            if (
                "max_cost_cny" in value
                or value.get("max_tokens") is not None
                or type(value.get("max_turns", max_turns)) is not int
                or value.get("max_turns", max_turns) != max_turns
            ):
                raise ValueError
        snapshot = await session.scalar(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == workspace_id, PricingSnapshot.id == pricing_id
            )
        )
        if snapshot is None or snapshot.workspace_id != workspace_id or snapshot.id != pricing_id:
            raise ValueError
        manifest[KEY] = freeze_simulator(profile, snapshot, seed=seed, max_turns=max_turns)
    except (TypeError, ValueError) as exc:
        raise AgentHubError(
            "INTERACTIVE_SIMULATOR_INVALID",
            "Dynamic DEV cases require profile, pricing, seed, turn limit and no budget caps.",
            422,
        ) from exc


class ExperimentService:
    def __init__(self, build_identity_provider: BuildIdentityProvider | None = None) -> None:
        self.build_identity_provider = build_identity_provider or EnvironmentBuildIdentityProvider()

    async def _default_read_only_policy(
        self, session: AsyncSession, workspace_id: UUID, user_id: UUID
    ) -> UUID:
        """Resolve the workspace's system READ_ONLY policy version for new experiments."""
        from packages.evaluation.policy.models import (
            EvaluationExecutionPolicy,
            EvaluationExecutionPolicyStatus,
            EvaluationExecutionPolicyVersion,
        )
        from packages.evaluation.policy.policy import policy_version_hash

        policy = await session.scalar(
            select(EvaluationExecutionPolicy).where(
                EvaluationExecutionPolicy.workspace_id == workspace_id,
                EvaluationExecutionPolicy.name == "system-read-only",
            )
        )
        if policy is None:
            policy = EvaluationExecutionPolicy(
                workspace_id=workspace_id,
                name="system-read-only",
                description="Default read-only execution policy",
                created_by=user_id,
            )
            session.add(policy)
            await session.flush()
        version = await session.scalar(
            select(EvaluationExecutionPolicyVersion)
            .where(
                EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
                EvaluationExecutionPolicyVersion.policy_id == policy.id,
                EvaluationExecutionPolicyVersion.status
                == EvaluationExecutionPolicyStatus.PUBLISHED.value,
            )
            .order_by(EvaluationExecutionPolicyVersion.revision.desc())
            .limit(1)
        )
        if version is not None:
            return version.id
        latest = await session.scalar(
            select(EvaluationExecutionPolicyVersion)
            .where(
                EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
                EvaluationExecutionPolicyVersion.policy_id == policy.id,
            )
            .order_by(EvaluationExecutionPolicyVersion.revision.desc())
            .limit(1)
        )
        payload = {"mode": "READ_ONLY", "tool_rules": {}, "limits": {}}
        version = EvaluationExecutionPolicyVersion(
            workspace_id=workspace_id,
            policy_id=policy.id,
            revision=(latest.revision + 1) if latest is not None else 1,
            mode="READ_ONLY",
            policy_hash=policy_version_hash(payload),
            status=EvaluationExecutionPolicyStatus.PUBLISHED.value,
            created_by=user_id,
        )
        session.add(version)
        await session.flush()
        return version.id

    async def create_experiment(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        name: str,
        description: str | None,
        dataset_version_id: UUID,
        split: str,
        purpose: str,
        repetitions: int = 1,
        evidence_level: str = EvaluationEvidenceLevel.DETERMINISTIC_CONFORMANCE.value,
        judge_profile: FrozenJudgeProfile | None = None,
        judge_ensemble: FrozenJudgeEnsemble | None = None,
        judge_pricing_ids: list[UUID] | None = None,
        interactive_version: str = "v2",
        interactive_slot_profile: FrozenJudgeProfile | None = None,
        interactive_slot_pricing_id: UUID | None = None,
        interactive_simulator_profile: FrozenJudgeProfile | None = None,
        interactive_simulator_pricing_id: UUID | None = None,
        interactive_simulator_seed: int | None = None,
        interactive_simulator_max_turns: int | None = None,
        execution_policy_version_id: UUID | None = None,
        profile_version_id: UUID | None = None,
        environment_profile_version_id: UUID | None = None,
        budget_policy: dict[str, Any] | None = None,
        legacy_mode: bool = False,
    ) -> EvaluationExperiment:
        self._require_permission(context, EVALUATION_MANAGE)
        normalized_name = self._required_text(name, "name", code="EVALUATION_EXPERIMENT_INVALID")
        self._validate_definition(split, purpose, repetitions)
        self._validate_evidence_level(evidence_level)
        self._validate_budget_policy(budget_policy)
        if split == "HOLDOUT":
            self._require_holdout_max_exposures(budget_policy)
        workspace_id = self._workspace_id(context)
        if execution_policy_version_id is None and not legacy_mode:
            execution_policy_version_id = await self._default_read_only_policy(
                session, workspace_id, self._user_id(context)
            )
        dataset_version = await session.scalar(
            select(EvaluationDatasetVersion).where(
                EvaluationDatasetVersion.workspace_id == workspace_id,
                EvaluationDatasetVersion.id == dataset_version_id,
            )
        )
        if dataset_version is None:
            raise AgentHubError(
                "EVALUATION_DATASET_VERSION_NOT_FOUND",
                "The dataset version was not found.",
                404,
            )
        if dataset_version.status != EvaluationDatasetVersionStatus.PUBLISHED:
            raise AgentHubError(
                "EVALUATION_DATASET_NOT_PUBLISHED",
                "Experiments require a published dataset version.",
                422,
            )
        split_query = select(func.count(EvaluationDatasetItem.id)).where(
            EvaluationDatasetItem.workspace_id == workspace_id,
            EvaluationDatasetItem.dataset_version_id == dataset_version.id,
            EvaluationDatasetItem.split == split,
        )
        split_count = await session.scalar(split_query)
        if not split_count:
            raise AgentHubError(
                "EVALUATION_DATASET_SPLIT_EMPTY",
                "The selected dataset split has no cases.",
                422,
            )
        claim_rubric = (
            judge_profile is not None and judge_profile.rubric == CLAIM_VERIFICATION_RUBRIC
        )
        if claim_rubric:
            # Count eligible rows in place, without exposing holdout answers to the caller.
            item = EvaluationDatasetItem
            eligible = await session.scalar(
                split_query.where(
                    item.category.in_(("KNOWLEDGE_QA", "NO_ANSWER")),
                    item.expected.contains({"open_ended": True}),
                    func.jsonb_typeof(item.expected["answer"]) == "string",
                    item.expected["answer"].astext.op("~")("[^[:space:]]"),
                    item.input["question"].astext.op("~")("[^[:space:]]"),
                )
            )
            if eligible != split_count:
                raise AgentHubError(
                    "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                    "Claim verification requires open-ended questions with reference answers.",
                    409,
                )
        build_sha = self.build_identity_provider.get_build_sha()
        if not build_sha:
            raise AgentHubError(
                "EXPERIMENT_BUILD_ID_UNKNOWN",
                "A formal experiment requires a validated build identity.",
                422,
            )
        closed_evidence = await _split_has_closed_evidence(
            session, workspace_id, dataset_version.id, split
        )
        execution_outcomes = await _split_has_execution_contract(
            session, workspace_id, dataset_version.id, split
        )
        try:
            evaluator_manifest = default_evaluator_manifest(
                judge_profile,
                judge_ensemble,
                interactive_version=interactive_version,
                closed_evidence=closed_evidence,
                execution_outcomes=execution_outcomes,
            )
        except ValueError as exc:
            raise AgentHubError(
                "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                "Unsupported interactive evaluator version.",
                422,
            ) from exc
        members = (
            judge_ensemble.members if judge_ensemble else ([judge_profile] if judge_profile else [])
        )
        if judge_pricing_ids is not None:
            from packages.evaluation.judge_billing import judge_prices

            _, refs = await judge_prices(session, workspace_id, members, ids=judge_pricing_ids)
            evaluator_manifest["judge_pricing"] = refs
        elif members and (budget_policy or {}).get("max_cost_amount") is not None:
            raise AgentHubError(
                "EVALUATION_JUDGE_PRICING_REQUIRED",
                "Cost-capped experiments require frozen pricing for each judge.",
                422,
            )
        if interactive_slot_profile is not None or interactive_slot_pricing_id is not None:
            from packages.evaluation.interactive_layer2 import freeze_layer2

            snapshot = await session.scalar(
                select(PricingSnapshot).where(
                    PricingSnapshot.workspace_id == workspace_id,
                    PricingSnapshot.id == interactive_slot_pricing_id,
                )
            )
            try:
                if (
                    interactive_version != "interactive-v3"
                    or not snapshot
                    or not interactive_slot_profile
                ):
                    raise ValueError
                evaluator_manifest["interactive_layer2"] = freeze_layer2(
                    interactive_slot_profile, snapshot
                )
            except (TypeError, ValueError) as exc:
                raise AgentHubError(
                    "INTERACTIVE_LAYER2_INVALID",
                    "A supported frozen flash profile and matching pricing snapshot are required.",
                    422,
                ) from exc
        if legacy_mode:
            evaluator_manifest["legacy_runtime_semantics"] = True
        scenario_item = await session.scalar(
            select(EvaluationDatasetItem.id)
            .where(
                EvaluationDatasetItem.workspace_id == workspace_id,
                EvaluationDatasetItem.dataset_version_id == dataset_version.id,
                EvaluationDatasetItem.split == split,
                EvaluationDatasetItem.input.has_key("scenario"),
                EvaluationDatasetItem.category == "MULTI_STEP",
            )
            .limit(1)
        )
        if scenario_item is not None:
            evaluator_manifest["scenario"] = {
                "input_schema_version": 1,
                "driver_version": "scripted-scenario-v2",
                "postcondition_version": "support-scenario-postcondition-v2",
                "recovery_policy": "fail_closed_no_fixture_replay",
            }
        # Only read structural flags for judged rows, never their reference text.
        interactive = EvaluationDatasetItem.category == "INTERACTIVE"
        has_facts = EvaluationDatasetItem.expected.has_key("required_facts")
        selected_items = await session.execute(
            select(
                case((interactive, EvaluationDatasetItem.input)),
                EvaluationDatasetItem.expected.has_key("answer"),
                has_facts,
            ).where(
                EvaluationDatasetItem.workspace_id == workspace_id,
                EvaluationDatasetItem.dataset_version_id == dataset_version.id,
                EvaluationDatasetItem.split == split,
                or_(interactive, has_facts),
            )
        )
        inputs = []
        fact_rows = 0
        for raw, has_answer, annotated in selected_items:
            if annotated:
                fact_rows += 1
                continue
            if has_answer and interactive_version != INTERACTIVE_V2_2_EVALUATOR_VERSION:
                raise AgentHubError(
                    "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                    "A closed interactive answer requires interactive-v2.2.",
                    409,
                )
            inputs.append(raw)
        fact_rubric = judge_profile is not None and judge_profile.rubric == REQUIRED_FACTS_RUBRIC
        if (fact_rubric and fact_rows != split_count) or (
            not fact_rubric and not claim_rubric and fact_rows
        ):
            raise AgentHubError(
                "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                "Use required-facts-veto with a split of annotated open-ended cases.",
                409,
            )
        await _freeze_interactive(
            session,
            evaluator_manifest,
            inputs,
            workspace_id=workspace_id,
            purpose=purpose,
            budget_policy=budget_policy,
            profile=interactive_simulator_profile,
            pricing_id=interactive_simulator_pricing_id,
            seed=interactive_simulator_seed,
            max_turns=interactive_simulator_max_turns,
        )
        experiment = EvaluationExperiment(
            workspace_id=workspace_id,
            name=normalized_name,
            description=description.strip() if description else None,
            dataset_version_id=dataset_version.id,
            dataset_content_hash=dataset_version.content_hash,
            dataset_schema_version=dataset_version.schema_version,
            split=split,
            purpose=purpose,
            repetitions=repetitions,
            evidence_level=evidence_level,
            status=EvaluationExperimentStatus.DRAFT,
            build_sha=build_sha,
            # The judge, when one is used, is frozen here with the deterministic
            # evaluators so it cannot be swapped underneath historical scores.
            evaluator_manifest=evaluator_manifest,
            execution_policy_version_id=execution_policy_version_id,
            profile_version_id=profile_version_id,
            environment_profile_version_id=environment_profile_version_id,
            budget_policy=budget_policy or {},
            created_by=self._user_id(context),
        )
        from packages.evaluation.scoring.preflight import require_compatible

        config = None
        if experiment.profile_version_id is not None:
            from packages.evaluation.scoring.judge_v2 import bind_profile_judge

            _, identity = await self._admit_profile(session, experiment)
            if inputs and interactive_version == INTERACTIVE_V2_2_EVALUATOR_VERSION:
                from packages.evaluation.scoring.legacy import validate_profile_interactive_manifest

                validate_profile_interactive_manifest(identity.config, evaluator_manifest)
            experiment.evaluator_manifest = bind_profile_judge(
                experiment.evaluator_manifest, identity.config
            )
            config = identity.config
        await require_compatible(session, experiment, config)
        session.add(experiment)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_CREATE_FAILED",
                "The experiment could not be recorded.",
                409,
            ) from exc
        return experiment

    async def list_experiments(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[EvaluationExperiment], int]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        total = await session.scalar(
            select(func.count())
            .select_from(EvaluationExperiment)
            .where(EvaluationExperiment.workspace_id == workspace_id)
        )
        statement = (
            select(EvaluationExperiment)
            .where(EvaluationExperiment.workspace_id == workspace_id)
            .order_by(EvaluationExperiment.created_at.desc(), EvaluationExperiment.id)
            .offset(offset)
        )
        if limit is not None:
            statement = statement.limit(limit)
        result = await session.scalars(statement)
        return list(result), int(total or 0)

    async def get_experiment(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
        for_update: bool = False,
    ) -> EvaluationExperiment:
        self._require_read(context) if not for_update else self._require_permission(
            context, EVALUATION_MANAGE
        )
        statement = select(EvaluationExperiment).where(
            EvaluationExperiment.workspace_id == self._workspace_id(context),
            EvaluationExperiment.id == experiment_id,
        )
        if for_update:
            # A row lock alone leaves a cached DRAFT unchanged after another
            # session finalizes. Don't autoflush stale edits into READY or
            # discard pending edits when refreshing inside no_autoflush.
            statement = statement.with_for_update().execution_options(autoflush=False)
            key = session.identity_key(EvaluationExperiment, experiment_id)
            cached = session.identity_map.get(key)
            if cached is not None and cached in session.dirty:
                status = await session.scalar(
                    statement.with_only_columns(EvaluationExperiment.status)
                )
                if status is None:
                    self._not_found(
                        "EVALUATION_EXPERIMENT_NOT_FOUND", "The experiment was not found."
                    )
                self._require_draft(status)
                await session.flush([cached])
            statement = statement.execution_options(populate_existing=True)
        experiment = await session.scalar(statement)
        if experiment is None:
            self._not_found("EVALUATION_EXPERIMENT_NOT_FOUND", "The experiment was not found.")
        return experiment

    async def list_variants(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
    ) -> list[EvaluationExperimentVariant]:
        await self.get_experiment(session, context=context, experiment_id=experiment_id)
        result = await session.scalars(
            select(EvaluationExperimentVariant)
            .where(
                EvaluationExperimentVariant.workspace_id == self._workspace_id(context),
                EvaluationExperimentVariant.experiment_id == experiment_id,
            )
            .order_by(EvaluationExperimentVariant.ordinal, EvaluationExperimentVariant.id)
        )
        return list(result)

    async def verify_release_variants(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run: EvaluationExperimentRun,
        variant_ids: tuple[UUID, UUID],
    ) -> tuple[EvaluationExperimentVariant, EvaluationExperimentVariant]:
        """Read the two immutable variants that actually belonged to a completed holdout."""
        experiment = await self.get_experiment(
            session, context=context, experiment_id=run.experiment_id
        )
        if (
            not experiment.spec_json
            or experiment.spec_hash != experiment_spec_hash(experiment.spec_json)
            or experiment.spec_hash != run.experiment_spec_hash
            or experiment.dataset_version_id != run.dataset_version_id
            or experiment.dataset_content_hash != run.dataset_hash
            or experiment.split != run.split
            or experiment.purpose != run.purpose
            or experiment.repetitions != run.repetitions
            or experiment.evidence_level != run.evidence_level
            or experiment.spec_json.get("build_sha") != experiment.build_sha
            or experiment.build_sha != run.git_commit
        ):
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
                "The holdout run does not match the frozen experiment.",
                409,
            )
        variants = await self.list_variants(session, context=context, experiment_id=experiment.id)
        if experiment.spec_json.get("variants") != [self._variant_spec(item) for item in variants]:
            raise AgentHubError(
                "EVALUATION_VARIANT_INTEGRITY_ERROR",
                "The experiment variants do not match the frozen manifest.",
                409,
            )
        await self.verify_ready_bindings(session, experiment, variants=list(variants), run=run)
        by_id = {item.id: item for item in variants}
        baseline, candidate = (by_id.get(variant_id) for variant_id in variant_ids)
        if baseline is None or candidate is None or baseline.id == candidate.id:
            raise AgentHubError(
                "EVALUATION_VARIANT_INTEGRITY_ERROR",
                "The comparison does not identify two variants of the holdout run.",
                409,
            )
        for variant in (baseline, candidate):
            await self._validate_stored_variant(session, context, variant, experiment.workspace_id)
        return baseline, candidate

    async def add_variant(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
        label: str,
        agent_version_id: UUID,
        pricing_snapshot_id: UUID,
        ordinal: int,
        variant_metadata: Mapping[str, Any] | None = None,
    ) -> EvaluationExperimentVariant:
        self._require_permission(context, EVALUATION_MANAGE)
        experiment = await self.get_experiment(
            session, context=context, experiment_id=experiment_id, for_update=True
        )
        self._require_draft(experiment.status)
        normalized_label = self._required_text(label, "label", code="EVALUATION_VARIANT_INVALID")
        if ordinal < 0 or ordinal >= 5:
            raise AgentHubError(
                "EVALUATION_VARIANT_INVALID", "ordinal must be between 0 and 4.", 422
            )
        current_count = await session.scalar(
            select(func.count(EvaluationExperimentVariant.id)).where(
                EvaluationExperimentVariant.workspace_id == experiment.workspace_id,
                EvaluationExperimentVariant.experiment_id == experiment.id,
            )
        )
        if current_count >= 5:
            raise AgentHubError(
                "EVALUATION_VARIANT_LIMIT",
                "An experiment may contain at most five variants.",
                422,
            )
        metadata = validate_variant_metadata(
            variant_metadata if variant_metadata is not None else {}
        )
        agent_version = await self._load_agent_version(
            session, experiment.workspace_id, agent_version_id
        )
        pricing_snapshot = await session.scalar(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == experiment.workspace_id,
                PricingSnapshot.id == pricing_snapshot_id,
            )
        )
        if pricing_snapshot is None:
            raise AgentHubError(
                "EVALUATION_PRICING_NOT_FOUND",
                "The pricing snapshot was not found.",
                404,
            )
        pricing_hash = reproducibility_module.pricing_snapshot_content_hash(pricing_snapshot)
        if pricing_hash != pricing_snapshot.content_hash:
            raise AgentHubError(
                "EVALUATION_PRICING_INTEGRITY_ERROR",
                "The pricing snapshot content hash is invalid.",
                422,
            )
        self._validate_pricing_model(agent_version.resolved_spec, pricing_snapshot)
        try:
            parsed = parse_frozen_agent_spec(
                agent_version.resolved_spec,
                workspace_id=experiment.workspace_id,
            )
            metadata, fallback_snapshot_ids = consume_fallback_pricing_request(
                metadata,
                parsed.model_plan,
                primary_snapshot_id=pricing_snapshot.id,
            )
            pricing_snapshots = await load_pricing_snapshots(
                session,
                workspace_id=experiment.workspace_id,
                snapshot_ids=(pricing_snapshot.id, *fallback_snapshot_ids),
            )
            metadata = build_frozen_pricing_chain(
                metadata,
                parsed.model_plan,
                pricing_snapshots,
            )
        except (AgentHubError, PricingChainError) as error:
            raise self._pricing_chain_error(error) from None
        if experiment.profile_version_id is not None:
            from packages.evaluation.scoring.preflight import require_agent_capabilities

            _, identity = await self._admit_profile(session, experiment)
            require_agent_capabilities(identity.config, parsed.runtime)
        snapshots = await self._freeze_knowledge(
            session, context, experiment.workspace_id, agent_version.resolved_spec
        )
        wiki_publications = await self._freeze_wiki_publications(
            session,
            context,
            experiment.workspace_id,
            agent_version.resolved_spec,
        )
        from packages.evaluation.judge import judge_family_report

        metadata.pop("judge_family", None)
        family = judge_family_report(
            (agent_version.resolved_spec.get("model") or {}).get("model", ""),
            experiment.evaluator_manifest or {},
        )
        if family["judge_families"]:
            metadata = validate_variant_metadata({**metadata, "judge_family": family})
        variant = EvaluationExperimentVariant(
            workspace_id=experiment.workspace_id,
            experiment_id=experiment.id,
            label=normalized_label,
            agent_version_id=agent_version.id,
            resolved_spec_hash=agent_version.resolved_spec_hash,
            pricing_snapshot_id=pricing_snapshot.id,
            pricing_snapshot_hash=pricing_hash,
            effective_knowledge_snapshots=snapshots,
            effective_wiki_publications=wiki_publications,
            variant_metadata=metadata,
            ordinal=ordinal,
        )
        variant.variant_hash = variant_hash(**frozen_variant_projection(variant))
        session.add(variant)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "EVALUATION_VARIANT_CONFLICT",
                "The variant label or ordinal is already used by this experiment.",
                409,
            ) from exc
        return variant

    async def _admit_profile(self, session: AsyncSession, experiment: EvaluationExperiment):
        from packages.evaluation.scoring.models import EvaluationProfileVersion
        from packages.evaluation.scoring.service import require_calibrated_scorers

        profile = await session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == experiment.workspace_id,
                EvaluationProfileVersion.id == experiment.profile_version_id,
            )
        )
        if profile is None or profile.status != "PUBLISHED":
            raise AgentHubError(
                "EVALUATION_PROFILE_INTEGRITY_ERROR",
                "The evaluation profile version is missing or not published.",
                409,
            )
        return profile, await require_calibrated_scorers(
            session, profile, manifest=getattr(experiment, "evaluator_manifest", None)
        )

    async def _runtime_binding_spec(
        self, session: AsyncSession, experiment: EvaluationExperiment, *, finalizing: bool = False
    ) -> dict[str, Any]:
        """Freeze execution policy / profile / environment / budget into the manifest spec."""
        runtime: dict[str, Any] = {}
        if experiment.execution_policy_version_id is not None:
            from packages.evaluation.policy.binding import _version_is_intact
            from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion

            version = await session.scalar(
                select(EvaluationExecutionPolicyVersion).where(
                    EvaluationExecutionPolicyVersion.workspace_id == experiment.workspace_id,
                    EvaluationExecutionPolicyVersion.id == experiment.execution_policy_version_id,
                )
            )
            if version is None or not _version_is_intact(version):
                raise AgentHubError(
                    "EVALUATION_POLICY_INTEGRITY_ERROR",
                    "The execution policy version is missing or has been tampered with.",
                    409,
                )
            runtime["execution_policy"] = {
                "version_id": str(version.id),
                "policy_hash": version.policy_hash,
                "mode": version.mode,
            }
        if experiment.profile_version_id is not None:
            from packages.evaluation.scoring.legacy import (
                validate_profile_interactive_manifest,
            )

            profile, profile_identity = await self._admit_profile(session, experiment)
            from packages.evaluation.scoring.judge_v2 import bind_profile_judge

            bind_profile_judge(experiment.evaluator_manifest, profile_identity.config, verify=True)
            has_interactive_item = await session.scalar(
                select(func.count(EvaluationDatasetItem.id)).where(
                    EvaluationDatasetItem.workspace_id == experiment.workspace_id,
                    EvaluationDatasetItem.dataset_version_id == experiment.dataset_version_id,
                    EvaluationDatasetItem.split == experiment.split,
                    EvaluationDatasetItem.category == "INTERACTIVE",
                )
            )
            if has_interactive_item:
                validate_profile_interactive_manifest(
                    profile_identity.config,
                    experiment.evaluator_manifest,
                )
            runtime["profile"] = {
                "version_id": str(profile.id),
                "profile_hash": profile.profile_hash,
                "revision": profile.revision,
            }
        if finalizing:
            from packages.evaluation.scoring.preflight import require_compatible

            await require_compatible(
                session,
                experiment,
                profile_identity.config if experiment.profile_version_id is not None else None,
            )
        if experiment.environment_profile_version_id is not None:
            from packages.evaluation.env_registry import EvaluationEnvironmentProfile

            env = await session.scalar(
                select(EvaluationEnvironmentProfile).where(
                    EvaluationEnvironmentProfile.workspace_id == experiment.workspace_id,
                    EvaluationEnvironmentProfile.id == experiment.environment_profile_version_id,
                )
            )
            if env is None or env.status != "PUBLISHED":
                raise AgentHubError(
                    "EVALUATION_ENV_PROFILE_INTEGRITY_ERROR",
                    "The environment profile is missing or not published.",
                    409,
                )
            runtime["environment"] = {
                "version_id": str(env.id),
                "version": env.version,
                "snapshot_hash": canonical_json_hash(
                    {
                        "kind": env.kind,
                        "version": env.version,
                        "capability_manifest": env.capability_manifest,
                        "resource_scope": env.resource_scope,
                    }
                ),
            }
        if experiment.budget_policy:
            runtime["budget_policy"] = experiment.budget_policy
            runtime["budget_policy_hash"] = canonical_json_hash(experiment.budget_policy)
        return runtime

    async def finalize_experiment(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
    ) -> EvaluationExperiment:
        self._require_permission(context, EVALUATION_MANAGE)
        experiment = await self.get_experiment(
            session, context=context, experiment_id=experiment_id, for_update=True
        )
        self._require_draft(experiment.status)
        dataset_version = await session.scalar(
            select(EvaluationDatasetVersion).where(
                EvaluationDatasetVersion.workspace_id == experiment.workspace_id,
                EvaluationDatasetVersion.id == experiment.dataset_version_id,
            )
        )
        if (
            dataset_version is None
            or dataset_version.status != EvaluationDatasetVersionStatus.PUBLISHED
            or dataset_version.content_hash != experiment.dataset_content_hash
            or dataset_version.schema_version != experiment.dataset_schema_version
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INTEGRITY_ERROR",
                "The experiment dataset binding is no longer valid.",
                409,
            )
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant)
                .where(
                    EvaluationExperimentVariant.workspace_id == experiment.workspace_id,
                    EvaluationExperimentVariant.experiment_id == experiment.id,
                )
                .order_by(EvaluationExperimentVariant.ordinal, EvaluationExperimentVariant.id)
            )
        )
        if not variants:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_NO_VARIANTS",
                "An experiment requires at least one variant.",
                422,
            )
        from packages.evaluation.paired_order import verify_case_order

        await verify_case_order(session, experiment, variants)
        for variant in variants:
            await self._validate_stored_variant(
                session,
                context,
                variant,
                experiment.workspace_id,
            )
        currency = await self._budget_currency(session, experiment, variants)
        if currency is not None:
            experiment.budget_policy = {**experiment.budget_policy, "max_cost_currency": currency}
        screen_hash = await self._check_knowledge_exclusions(session, experiment, variants)
        spec = self._project_definition(
            experiment,
            variants,
            await self._runtime_binding_spec(session, experiment, finalizing=True),
        )
        if screen_hash is not None:
            spec["semantic_screen_hash"] = screen_hash
        experiment.spec_json = spec
        experiment.spec_hash = experiment_spec_hash(spec)
        experiment.status = EvaluationExperimentStatus.READY
        await session.commit()
        return experiment

    @staticmethod
    async def _check_knowledge_exclusions(session, experiment, variants) -> str | None:
        from packages.evaluation.contamination import assert_clean_knowledge

        return await assert_clean_knowledge(
            session,
            workspace_id=experiment.workspace_id,
            dataset_version_id=experiment.dataset_version_id,
            split=experiment.split,
            variants=variants,
        )

    def _project_definition(self, experiment, variants, runtime) -> dict[str, Any]:
        """Project persisted bindings without resolving LATEST a second time."""
        return {
            "schema_version": EVALUATION_SCHEMA_VERSION,
            "dataset": {
                "version_id": str(experiment.dataset_version_id),
                "content_hash": experiment.dataset_content_hash,
                "schema_version": experiment.dataset_schema_version,
            },
            "split": experiment.split,
            "purpose": experiment.purpose,
            "repetitions": experiment.repetitions,
            "evidence_level": experiment.evidence_level,
            "build_sha": experiment.build_sha,
            "variants": [self._variant_spec(variant) for variant in variants],
            "evaluator_manifest": experiment.evaluator_manifest,
            "runtime": runtime,
        }

    @staticmethod
    async def _budget_currency(session, experiment, variants) -> str | None:
        policy = experiment.budget_policy or {}
        if policy.get("max_cost_amount") is None:
            return None
        try:
            return await frozen_budget_currency(
                session,
                workspace_id=experiment.workspace_id,
                variants=variants,
                manifest=experiment.evaluator_manifest,
                requested=policy.get("max_cost_currency"),
            )
        except PricingChainError as exc:
            raise AgentHubError("EVALUATION_BUDGET_POLICY_INVALID", str(exc), 422) from exc

    async def verify_ready_bindings(
        self,
        session: AsyncSession,
        experiment: EvaluationExperiment,
        *,
        variants: list[EvaluationExperimentVariant] | None = None,
        run: EvaluationExperimentRun | None = None,
    ) -> str | None:
        """Check mutable columns against the frozen definition before exposure and dispatch."""
        runtime = await self._runtime_binding_spec(session, experiment)
        if variants is None:
            variants = list(
                await session.scalars(
                    select(EvaluationExperimentVariant).where(
                        EvaluationExperimentVariant.workspace_id == experiment.workspace_id,
                        EvaluationExperimentVariant.experiment_id == experiment.id,
                    )
                )
            )
        ordered = sorted(variants, key=lambda item: (item.ordinal, item.id))
        projection = self._project_definition(experiment, ordered, runtime)
        if "semantic_screen_hash" in experiment.spec_json:
            projection["semantic_screen_hash"] = experiment.spec_json["semantic_screen_hash"]
        # Pre-policy experiments did not serialize an empty runtime binding.
        if not runtime and "runtime" not in experiment.spec_json:
            projection.pop("runtime")
        if (
            not ordered
            or experiment_spec_hash(projection) != experiment.spec_hash
            or (
                run is not None
                and (
                    run.execution_policy_version_id != experiment.execution_policy_version_id
                    or canonical_json_hash(run.budget_policy)
                    != canonical_json_hash(experiment.budget_policy)
                    or run.environment_profile_version_id
                    != experiment.environment_profile_version_id
                    or run.profile_version_id != experiment.profile_version_id
                    or run.evidence_level != experiment.evidence_level
                )
            )
        ):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "Experiment bindings differ from the finalized specification.",
                409,
            )
        # Verify older amount-only policies without rewriting a published spec.
        currency = await self._budget_currency(session, experiment, ordered)
        screen_hash = await self._check_knowledge_exclusions(session, experiment, ordered)
        if screen_hash != experiment.spec_json.get("semantic_screen_hash"):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_UNVERIFIABLE",
                "Semantic screening coverage changed after finalization.",
                409,
            )
        return currency

    async def create_run(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
        commit: bool = True,
    ) -> tuple[EvaluationExperimentRun, int | None]:
        self._require_permission(context, EVALUATION_RUN)
        experiment = await session.scalar(
            select(EvaluationExperiment)
            .where(
                EvaluationExperiment.workspace_id == self._workspace_id(context),
                EvaluationExperiment.id == experiment_id,
            )
            .with_for_update()
        )
        if experiment is None:
            self._not_found("EVALUATION_EXPERIMENT_NOT_FOUND", "The experiment was not found.")
        if experiment.status != EvaluationExperimentStatus.READY:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_NOT_READY",
                "Only a READY experiment can create a run.",
                409,
            )
        if not experiment.spec_json or not experiment.spec_hash:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
                "The experiment specification is missing.",
                409,
            )
        if experiment_spec_hash(experiment.spec_json) != experiment.spec_hash:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
                "The experiment specification hash is invalid.",
                409,
            )
        await self.verify_ready_bindings(session, experiment)
        from packages.evaluation.paired_order import verify_case_order

        await verify_case_order(session, experiment)
        await verify_split_scorer_bindings(session, experiment)
        await self.check_support_pilot_plan(session, experiment, check_available=True)
        run = EvaluationExperimentRun(
            workspace_id=experiment.workspace_id,
            experiment_id=experiment.id,
            status=EvaluationExperimentRunStatus.QUEUED,
            git_commit=experiment.build_sha,
            dataset_version_id=experiment.dataset_version_id,
            dataset_hash=experiment.dataset_content_hash,
            experiment_spec_hash=experiment.spec_hash,
            execution_policy_version_id=experiment.execution_policy_version_id,
            profile_version_id=experiment.profile_version_id,
            environment_profile_version_id=experiment.environment_profile_version_id,
            budget_policy=experiment.budget_policy,
            split=experiment.split,
            purpose=experiment.purpose,
            repetitions=experiment.repetitions,
            evidence_level=experiment.evidence_level,
            created_by=self._user_id(context),
        )
        exposure_index: int | None = None
        if experiment.split == "HOLDOUT":
            max_exposures = self._require_holdout_max_exposures(experiment.budget_policy)
            from packages.evaluation.history.holdout import (
                FORMAL_HOLDOUT_RELEASE_CYCLE,
                LEGACY_HOLDOUT_RELEASE_CYCLES,
                EvaluationHoldoutBudget,
            )
            from packages.evaluation.history.holdout_service import HoldoutBudgetService

            dataset_version = await session.scalar(
                select(EvaluationDatasetVersion)
                .where(
                    EvaluationDatasetVersion.workspace_id == experiment.workspace_id,
                    EvaluationDatasetVersion.id == experiment.dataset_version_id,
                )
                .with_for_update()
            )
            if (
                dataset_version is None
                or dataset_version.status != EvaluationDatasetVersionStatus.PUBLISHED
            ):
                raise AgentHubError(
                    "EVALUATION_DATASET_NOT_PUBLISHED",
                    "The holdout dataset version is no longer published.",
                    409,
                )
            if (
                dataset_version.content_hash != experiment.dataset_content_hash
                or dataset_version.schema_version != experiment.dataset_schema_version
            ):
                raise AgentHubError(
                    "EVALUATION_DATASET_INTEGRITY_ERROR",
                    "The holdout dataset differs from the frozen experiment.",
                    409,
                )
            legacy_cap = await session.scalar(
                select(func.min(EvaluationHoldoutBudget.max_exposures)).where(
                    EvaluationHoldoutBudget.workspace_id == experiment.workspace_id,
                    EvaluationHoldoutBudget.dataset_version_id == experiment.dataset_version_id,
                    EvaluationHoldoutBudget.release_cycle.in_(LEGACY_HOLDOUT_RELEASE_CYCLES),
                )
            )
            if legacy_cap is not None and max_exposures > int(legacy_cap):
                raise AgentHubError(
                    "EVALUATION_HOLDOUT_BUDGET_POLICY_CONFLICT",
                    "The request would expand a frozen legacy HOLDOUT exposure limit.",
                    409,
                )
            exposure_totals = (
                await session.execute(
                    select(
                        func.count(EvaluationExperimentHoldoutExposure.id),
                        func.coalesce(
                            func.max(EvaluationExperimentHoldoutExposure.exposure_index), 0
                        ),
                    ).where(
                        EvaluationExperimentHoldoutExposure.workspace_id == experiment.workspace_id,
                        EvaluationExperimentHoldoutExposure.dataset_version_id
                        == experiment.dataset_version_id,
                    )
                )
            ).one()
            existing_exposure_count, latest_exposure_index = exposure_totals
            exposure_index = int(latest_exposure_index) + 1
            await HoldoutBudgetService(session).reserve(
                workspace_id=experiment.workspace_id,
                dataset_version_id=experiment.dataset_version_id,
                release_cycle=FORMAL_HOLDOUT_RELEASE_CYCLE,
                max_exposures=max_exposures,
                existing_used_exposures=int(existing_exposure_count),
                created_by=self._user_id(context),
            )
        try:
            session.add(run)
            if experiment.split == "HOLDOUT":
                await session.flush()
                session.add(
                    EvaluationExperimentHoldoutExposure(
                        workspace_id=experiment.workspace_id,
                        dataset_version_id=experiment.dataset_version_id,
                        experiment_id=experiment.id,
                        experiment_run_id=run.id,
                        exposure_index=exposure_index,
                        purpose=experiment.purpose,
                        created_by=self._user_id(context),
                    )
                )
                experiment.holdout_exposure_index = exposure_index
            if commit:
                await session.commit()
            else:
                # External runs publish the exposure and complete trial plan atomically.
                await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_RUN_CREATE_FAILED",
                "The experiment run could not be queued.",
                409,
            ) from exc
        return run, exposure_index

    @staticmethod
    async def check_support_pilot_plan(
        session: AsyncSession, experiment: EvaluationExperiment, *, check_available: bool = False
    ) -> None:
        from decimal import Decimal, InvalidOperation

        from packages.agent_runtime.run_budget_ledger import RunBudgetLedgerError
        from packages.agent_runtime.support_pilot_budget import (
            SUPPORT_PILOT_LIMITS,
            check_support_pilot_available,
            lock_support_pilot,
        )
        from packages.core.config.settings import get_settings
        from packages.evaluation.case_budget_config import load_case_budget_registry
        from packages.evaluation.case_budget_pricing import (
            CaseBudgetPricingError,
            conservative_case_attempt_maximum,
        )

        pilot = await lock_support_pilot(session, experiment.workspace_id)
        if pilot is None:
            return
        stage = {
            ("DEV", "DEVELOPMENT"): "DEV",
            ("HOLDOUT", "RELEASE_GATE"): "HOLDOUT",
        }.get((experiment.split, experiment.purpose))
        items = list(
            await session.scalars(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == experiment.workspace_id,
                    EvaluationDatasetItem.dataset_version_id == experiment.dataset_version_id,
                    EvaluationDatasetItem.split == experiment.split,
                )
            )
        )
        try:
            caps = [Decimal(item.input["max_cost_cny"]) for item in items]
        except (KeyError, InvalidOperation, TypeError, ValueError):
            caps = []
        if (
            stage is None
            or not caps
            or any(item.category != "INTERACTIVE" for item in items)
            or any(not cap.is_finite() or cap <= 0 for cap in caps)
        ):
            raise AgentHubError(
                "SUPPORT_PILOT_PLAN_UNFUNDED",
                "Every selected pilot item needs a funded interactive case cap.",
                409,
            )
        variants = experiment.spec_json["variants"]
        metered = pilot.metered_basis is not None
        if stage == "HOLDOUT" and metered and not check_available:
            # The API validated the case envelope before recording exposure.
            # The worker enforces every actual reservation against the shared pilot cap.
            return
        first_attempt_quote: Decimal | None = None
        if stage == "HOLDOUT" and check_available:
            try:
                registry = load_case_budget_registry(
                    get_settings().evaluation_case_budget_attestations_path
                )
                proof = registry.get(pilot.attestation_id)
                if (
                    proof is not None
                    and registry.for_binding(
                        workspace_id=experiment.workspace_id,
                        route=proof.route,
                        pricing_snapshot_id=proof.pricing_snapshot_id,
                        pricing_snapshot_hash=proof.pricing_snapshot_hash,
                    )
                    != proof
                ):
                    proof = None
                quote = conservative_case_attempt_maximum(proof) if proof is not None else None
            except CaseBudgetPricingError:
                proof, quote = None, None
            limit = proof.request_evidence.max_attempts_per_episode if proof else None
            if (
                proof is None
                or proof.workspace_id != experiment.workspace_id
                or quote is None
                or limit is None
                or any(cap < quote * limit for cap in caps)
                or any(
                    variant.get("pricing_snapshot_id") != str(proof.pricing_snapshot_id)
                    or variant.get("pricing_snapshot_hash") != proof.pricing_snapshot_hash
                    for variant in variants
                )
            ):
                raise AgentHubError(
                    "SUPPORT_PILOT_PLAN_UNFUNDED",
                    "HOLDOUT requires a reviewed dispatch limit and full coverage for each case.",
                    409,
                )
            first_attempt_quote = quote
        # For usage-metered HOLDOUT, a confirmed receipt takes the place of a
        # hold in the shared ledger. Only a request about to run needs its full
        # hold, even though each case retains its own cumulative ceiling.
        maximum = (
            first_attempt_quote
            if first_attempt_quote is not None and metered
            else sum(caps, Decimal(0)) * len(variants) * experiment.repetitions
        )
        if maximum > SUPPORT_PILOT_LIMITS[stage]:
            raise AgentHubError(
                "SUPPORT_PILOT_PLAN_UNFUNDED",
                "The frozen pilot plan exceeds its stage ceiling.",
                409,
            )
        if check_available:
            try:
                await check_support_pilot_available(
                    session, experiment.workspace_id, stage, maximum, metered=metered
                )
            except RunBudgetLedgerError as error:
                raise AgentHubError(error.code, error.message, 409) from None

    async def get_run(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> tuple[EvaluationExperimentRun, int | None]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        run = await session.scalar(
            select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == workspace_id,
                EvaluationExperimentRun.id == run_id,
            )
        )
        if run is None:
            self._not_found(
                "EVALUATION_EXPERIMENT_RUN_NOT_FOUND", "The experiment run was not found."
            )
        exposure_index = await session.scalar(
            select(EvaluationExperimentHoldoutExposure.exposure_index).where(
                EvaluationExperimentHoldoutExposure.workspace_id == workspace_id,
                EvaluationExperimentHoldoutExposure.experiment_run_id == run.id,
            )
        )
        return run, exposure_index

    async def list_experiment_runs(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[EvaluationExperimentRun]:
        """Runs of one experiment, newest first, for the experiment page."""

        await self.get_experiment(session, context=context, experiment_id=experiment_id)
        return list(
            await session.scalars(
                select(EvaluationExperimentRun)
                .where(
                    EvaluationExperimentRun.workspace_id == self._workspace_id(context),
                    EvaluationExperimentRun.experiment_id == experiment_id,
                )
                .order_by(EvaluationExperimentRun.created_at.desc(), EvaluationExperimentRun.id)
                .limit(limit)
                .offset(offset)
            )
        )

    async def list_case_results(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Per-case execution rows for one experiment run, with a total count."""

        run, _ = await self.get_run(session, context=context, run_id=run_id)
        del run
        conditions = [
            EvaluationExperimentCaseResult.workspace_id == self._workspace_id(context),
            EvaluationExperimentCaseResult.experiment_run_id == run_id,
        ]
        if status is not None:
            conditions.append(EvaluationExperimentCaseResult.status == status)
        total = await session.scalar(
            select(func.count()).select_from(EvaluationExperimentCaseResult).where(*conditions)
        )
        items = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult)
                .where(*conditions)
                .order_by(
                    EvaluationExperimentCaseResult.created_at,
                    EvaluationExperimentCaseResult.id,
                )
                .limit(limit)
                .offset(offset)
            )
        )
        return {"total": int(total or 0), "items": items}

    async def request_run_cancel(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> EvaluationExperimentRun:
        self._require_permission(context, EVALUATION_RUN)
        run, _ = await request_cancellation(
            session, run_id=run_id, workspace_id=self._workspace_id(context), context=context
        )
        if run is None:
            self._not_found(
                "EVALUATION_EXPERIMENT_RUN_NOT_FOUND", "The experiment run was not found."
            )
        await session.commit()
        return run

    async def run_progress(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, int | float]:
        run, _ = await self.get_run(session, context=context, run_id=run_id)
        del run
        rows = await session.execute(
            select(EvaluationExperimentCaseResult.status, func.count())
            .where(
                EvaluationExperimentCaseResult.workspace_id == self._workspace_id(context),
                EvaluationExperimentCaseResult.experiment_run_id == run_id,
            )
            .group_by(EvaluationExperimentCaseResult.status)
        )
        counts = {str(status): int(count) for status, count in rows}
        total = sum(counts.values())
        completed = counts.get("SUCCEEDED", 0)
        failed = counts.get("FAILED", 0)
        cancelled = counts.get("CANCELLED", 0)
        return {
            "total": total,
            "pending": counts.get("PENDING", 0),
            "running": counts.get("RUNNING", 0),
            "completed": completed,
            "failed": failed,
            "cancelled": cancelled,
            "progress": 1.0 if total == 0 else (completed + failed + cancelled) / total,
        }

    async def holdout_exposure_count(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        experiment_id: UUID,
    ) -> int:
        await self.get_experiment(session, context=context, experiment_id=experiment_id)
        count = await session.scalar(
            select(func.count(EvaluationExperimentHoldoutExposure.id)).where(
                EvaluationExperimentHoldoutExposure.workspace_id == self._workspace_id(context),
                EvaluationExperimentHoldoutExposure.experiment_id == experiment_id,
            )
        )
        return int(count or 0)

    async def _freeze_knowledge(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        workspace_id: UUID,
        resolved_spec: Mapping[str, Any],
    ) -> list[dict[str, str]]:
        if resolved_spec.get("spec_schema_version") == 1:
            # M4-C stored only pinned IDs and hashes. Recover the KB from that
            # exact snapshot, never from the current agent or active revisions.
            if UUID(context.workspace_id) != workspace_id:
                raise self._agent_integrity_error()
            legacy = parse_frozen_agent_spec(resolved_spec, workspace_id=workspace_id)
            try:
                snapshots = await KnowledgeSnapshotService().resolve_legacy_pins(
                    session,
                    workspace_id,
                    [(ref.snapshot_id, ref.snapshot_hash) for ref in legacy.knowledge_bindings],
                )
            except (AgentHubError, ValueError):
                raise AgentHubError(
                    "EVALUATION_KNOWLEDGE_SNAPSHOT_INVALID",
                    "The pinned knowledge snapshot is invalid.",
                    422,
                ) from None
            records = [
                {
                    "knowledge_base_id": str(row.knowledge_base_id),
                    "binding_mode": "PINNED",
                    "snapshot_id": str(row.snapshot_id),
                    "snapshot_content_hash": row.content_hash,
                }
                for row in snapshots
            ]
            return normalize_knowledge_snapshots(records)
        retrieval = resolved_spec.get("retrieval")
        if not isinstance(retrieval, Mapping):
            raise self._agent_integrity_error()
        bindings = retrieval.get("knowledge_bindings")
        if bindings is None:
            if retrieval.get("knowledge_snapshots"):
                raise self._agent_integrity_error()
            return []
        if not isinstance(bindings, list):
            raise self._agent_integrity_error()
        snapshot_service = KnowledgeSnapshotService()
        frozen: list[dict[str, str]] = []
        knowledge_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        for binding in bindings:
            if not isinstance(binding, Mapping):
                raise self._agent_integrity_error()
            try:
                knowledge_base_id = UUID(str(binding["knowledge_base_id"]))
            except (KeyError, ValueError, TypeError):
                raise self._agent_integrity_error() from None
            binding_mode = binding.get("binding_mode")
            if binding_mode == "LATEST":
                snapshot = await snapshot_service.resolve_snapshot(
                    session,
                    knowledge_context,
                    knowledge_base_id,
                    "LATEST",
                )
                snapshot_id = snapshot.snapshot_id
                snapshot_hash = snapshot.content_hash
            elif binding_mode == "PINNED":
                try:
                    snapshot_id = UUID(str(binding["snapshot_id"]))
                    snapshot_hash = str(binding["snapshot_hash"])
                except (KeyError, ValueError, TypeError):
                    raise self._agent_integrity_error() from None
                snapshot = await session.scalar(
                    select(KnowledgeSnapshot).where(
                        KnowledgeSnapshot.workspace_id == workspace_id,
                        KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
                        KnowledgeSnapshot.id == snapshot_id,
                    )
                )
                if snapshot is None or snapshot.content_hash != snapshot_hash:
                    raise AgentHubError(
                        "EVALUATION_KNOWLEDGE_SNAPSHOT_INVALID",
                        "The pinned knowledge snapshot is invalid.",
                        422,
                    )
            else:
                raise self._agent_integrity_error()
            frozen.append(
                {
                    "knowledge_base_id": str(knowledge_base_id),
                    "binding_mode": str(binding_mode),
                    "snapshot_id": str(snapshot_id),
                    "snapshot_content_hash": snapshot_hash,
                }
            )
        return normalize_knowledge_snapshots(frozen)

    async def _freeze_wiki_publications(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        workspace_id: UUID,
        resolved_spec: Mapping[str, Any],
    ) -> list[dict[str, str]]:
        """Freeze the version's Wiki binding into the variant.

        The binding was resolved once at publish; a LATEST intent is never
        re-resolved here. Freezing verifies the frozen publication still
        exists under its hash, so an experiment cannot be created against a
        binding the runtime would refuse.
        """

        if not isinstance(resolved_spec, Mapping):
            raise self._agent_integrity_error()
        binding = resolved_spec.get("wiki_binding")
        if binding is None:
            return []
        if not isinstance(binding, Mapping):
            raise self._agent_integrity_error()
        try:
            knowledge_base_id = UUID(str(binding["knowledge_base_id"]))
            publication_id = UUID(str(binding["wiki_publication_id"]))
            publication_hash = str(binding["publication_hash"])
            binding_mode = str(binding["binding_mode"])
        except (KeyError, TypeError, ValueError):
            raise self._agent_integrity_error() from None
        if binding_mode not in {"PINNED", "LATEST"}:
            raise self._agent_integrity_error()
        publication = await session.scalar(
            select(WikiCompilation).where(
                WikiCompilation.workspace_id == workspace_id,
                WikiCompilation.knowledge_base_id == knowledge_base_id,
                WikiCompilation.id == publication_id,
            )
        )
        if (
            publication is None
            or publication.status != "PUBLISHED"
            or publication.content_hash != publication_hash
        ):
            raise AgentHubError(
                "EVALUATION_WIKI_PUBLICATION_INVALID",
                "The frozen Wiki publication is invalid.",
                422,
            )
        wiki_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        try:
            await WikiService().sources(
                session,
                wiki_context,
                publication,
                require_current=False,
            )
        except AgentHubError as error:
            if error.code == "WIKI_SOURCE_REVOKED":
                raise AgentHubError(
                    "EVALUATION_WIKI_PUBLICATION_INVALID",
                    "The frozen Wiki publication includes a revoked source.",
                    422,
                ) from None
            raise
        return normalize_wiki_publications(
            [
                {
                    "knowledge_base_id": str(knowledge_base_id),
                    "binding_mode": binding_mode,
                    "wiki_publication_id": str(publication_id),
                    "publication_hash": publication_hash,
                }
            ]
        )

    async def _validate_stored_variant(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        variant: EvaluationExperimentVariant,
        workspace_id: UUID,
    ) -> None:
        agent_version = await self._load_agent_version(
            session, workspace_id, variant.agent_version_id
        )
        if agent_version.resolved_spec_hash != variant.resolved_spec_hash:
            raise self._agent_integrity_error()
        pricing_snapshot = await session.scalar(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == workspace_id,
                PricingSnapshot.id == variant.pricing_snapshot_id,
            )
        )
        if pricing_snapshot is None:
            raise AgentHubError(
                "EVALUATION_PRICING_NOT_FOUND",
                "The pricing snapshot was not found.",
                404,
            )
        snapshot_hash = reproducibility_module.pricing_snapshot_content_hash(pricing_snapshot)
        if snapshot_hash != variant.pricing_snapshot_hash:
            raise AgentHubError(
                "EVALUATION_PRICING_INTEGRITY_ERROR",
                "The pricing snapshot changed after variant creation.",
                409,
            )
        self._validate_pricing_model(agent_version.resolved_spec, pricing_snapshot)
        try:
            parsed = parse_frozen_agent_spec(
                agent_version.resolved_spec,
                workspace_id=workspace_id,
            )
            snapshot_ids = pricing_snapshot_ids_from_metadata(
                variant.variant_metadata,
                model_count=len(parsed.model_plan.chain),
                primary_snapshot_id=variant.pricing_snapshot_id,
            )
            pricing_snapshots = await load_pricing_snapshots(
                session,
                workspace_id=workspace_id,
                snapshot_ids=snapshot_ids,
            )
            validate_frozen_pricing_chain(
                variant.variant_metadata,
                parsed.model_plan,
                pricing_snapshots,
                primary_snapshot_id=variant.pricing_snapshot_id,
                primary_snapshot_hash=variant.pricing_snapshot_hash,
            )
        except (AgentHubError, PricingChainError) as error:
            raise self._pricing_chain_error(error, status_code=409) from None
        snapshots = normalize_knowledge_snapshots(variant.effective_knowledge_snapshots)
        for item in snapshots:
            snapshot = await session.scalar(
                select(KnowledgeSnapshot).where(
                    KnowledgeSnapshot.workspace_id == workspace_id,
                    KnowledgeSnapshot.knowledge_base_id == UUID(item["knowledge_base_id"]),
                    KnowledgeSnapshot.id == UUID(item["snapshot_id"]),
                )
            )
            if snapshot is None or snapshot.content_hash != item["snapshot_content_hash"]:
                raise AgentHubError(
                    "EVALUATION_KNOWLEDGE_SNAPSHOT_INVALID",
                    "The frozen knowledge snapshot is invalid.",
                    409,
                )
        wiki_publications = normalize_wiki_publications(variant.effective_wiki_publications)
        spec_binding = (agent_version.resolved_spec or {}).get("wiki_binding")
        if wiki_publications:
            if not isinstance(spec_binding, Mapping):
                raise self._agent_integrity_error()
            try:
                spec_publication_id = UUID(str(spec_binding["wiki_publication_id"]))
                spec_publication_hash = str(spec_binding["publication_hash"])
                spec_knowledge_base_id = UUID(str(spec_binding["knowledge_base_id"]))
            except (KeyError, TypeError, ValueError):
                raise self._agent_integrity_error() from None
            for item in wiki_publications:
                publication = await session.scalar(
                    select(WikiCompilation).where(
                        WikiCompilation.workspace_id == workspace_id,
                        WikiCompilation.knowledge_base_id == UUID(item["knowledge_base_id"]),
                        WikiCompilation.id == UUID(item["wiki_publication_id"]),
                    )
                )
                if (
                    publication is None
                    or publication.status != "PUBLISHED"
                    or publication.content_hash != item["publication_hash"]
                ):
                    raise AgentHubError(
                        "EVALUATION_WIKI_PUBLICATION_INVALID",
                        "The frozen Wiki publication is invalid.",
                        409,
                    )
                wiki_context = context.model_copy(
                    update={"permissions": context.permissions | frozenset({"knowledge_run"})}
                )
                try:
                    await WikiService().sources(
                        session,
                        wiki_context,
                        publication,
                        require_current=False,
                    )
                except AgentHubError as error:
                    if error.code == "WIKI_SOURCE_REVOKED":
                        raise AgentHubError(
                            "EVALUATION_WIKI_PUBLICATION_INVALID",
                            "The frozen Wiki publication includes a revoked source.",
                            409,
                        ) from None
                    raise
                if (
                    UUID(item["wiki_publication_id"]) != spec_publication_id
                    or item["publication_hash"] != spec_publication_hash
                    or UUID(item["knowledge_base_id"]) != spec_knowledge_base_id
                ):
                    raise self._agent_integrity_error()
        elif spec_binding is not None:
            raise self._agent_integrity_error()
        expected_hash = variant_hash(**frozen_variant_projection(variant))
        if expected_hash != variant.variant_hash:
            raise AgentHubError(
                "EVALUATION_VARIANT_INTEGRITY_ERROR",
                "The variant content hash is invalid.",
                409,
            )

    async def _load_agent_version(
        self, session: AsyncSession, workspace_id: UUID, agent_version_id: UUID
    ) -> AgentVersion:
        agent_version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.id == agent_version_id,
            )
        )
        if agent_version is None:
            self._not_found(
                "EVALUATION_AGENT_VERSION_NOT_FOUND", "The agent version was not found."
            )
        if agent_version.workspace_id != workspace_id:
            raise self._agent_integrity_error()
        try:
            verified_agent_spec(agent_version)
        except AgentHubError as exc:
            raise self._agent_integrity_error() from exc
        return agent_version

    @staticmethod
    def _variant_spec(variant: EvaluationExperimentVariant) -> dict[str, Any]:
        return {
            "label": variant.label,
            "ordinal": variant.ordinal,
            "agent_version_id": str(variant.agent_version_id),
            "resolved_spec_hash": variant.resolved_spec_hash,
            "knowledge_snapshots": normalize_knowledge_snapshots(
                variant.effective_knowledge_snapshots
            ),
            "pricing_snapshot_id": str(variant.pricing_snapshot_id),
            "pricing_snapshot_hash": variant.pricing_snapshot_hash,
            "variant_metadata": dict(variant.variant_metadata),
            "variant_hash": variant.variant_hash,
        }

    @staticmethod
    def _validate_pricing_model(resolved_spec: Mapping[str, Any], pricing: PricingSnapshot) -> None:
        model = resolved_spec.get("model")
        if not isinstance(model, Mapping):
            raise ExperimentService._agent_integrity_error()
        if model.get("provider") != pricing.provider or model.get("model") != pricing.model:
            raise AgentHubError(
                "EVALUATION_PRICING_MODEL_MISMATCH",
                "The pricing provider/model does not match the AgentVersion.",
                422,
            )

    @staticmethod
    def _pricing_chain_error(error: Exception, *, status_code: int = 422) -> AgentHubError:
        if isinstance(error, AgentHubError):
            return error
        return AgentHubError(
            "EVALUATION_PRICING_CHAIN_INVALID",
            str(error) or "The frozen pricing chain is invalid.",
            status_code,
        )

    @staticmethod
    def _validate_definition(split: str, purpose: str, repetitions: int) -> None:
        if split not in {"DEV", "HOLDOUT"} or purpose not in {
            EvaluationExperimentPurpose.DEVELOPMENT,
            EvaluationExperimentPurpose.HOLDOUT_VALIDATION,
            EvaluationExperimentPurpose.RELEASE_GATE,
        }:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID", "The experiment definition is invalid.", 422
            )
        if (purpose == EvaluationExperimentPurpose.DEVELOPMENT and split != "DEV") or (
            purpose
            in {
                EvaluationExperimentPurpose.HOLDOUT_VALIDATION,
                EvaluationExperimentPurpose.RELEASE_GATE,
            }
            and split != "HOLDOUT"
        ):
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID",
                "The experiment purpose and split do not match.",
                422,
            )
        if isinstance(repetitions, bool) or not 1 <= repetitions <= 5:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID",
                "repetitions must be between 1 and 5.",
                422,
            )

    @staticmethod
    def _validate_budget_policy(budget_policy: dict[str, Any] | None) -> None:
        # Import lazily because the runner also uses ExperimentService.
        from packages.core.config.settings import get_settings
        from packages.evaluation.runner import _parse_run_execution_policy

        settings = get_settings()
        try:
            _parse_run_execution_policy(budget_policy, settings=settings)
        except ValueError as exc:
            raise AgentHubError("EVALUATION_BUDGET_POLICY_INVALID", str(exc), 422) from exc

    @staticmethod
    def _require_holdout_max_exposures(budget_policy: Mapping[str, Any] | None) -> int:
        from packages.evaluation.history.holdout import MAX_HOLDOUT_EXPOSURES

        max_exposures = (budget_policy or {}).get("holdout_max_exposures")
        if (
            not isinstance(max_exposures, int)
            or isinstance(max_exposures, bool)
            or max_exposures <= 0
            or max_exposures > MAX_HOLDOUT_EXPOSURES
        ):
            raise AgentHubError(
                "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED",
                "Formal HOLDOUT experiments require an explicit positive "
                "holdout_max_exposures budget policy.",
                422,
            )
        return max_exposures

    @staticmethod
    def _validate_evidence_level(evidence_level: str) -> None:
        if evidence_level not in EVIDENCE_LEVELS:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID",
                "The evidence level is invalid.",
                422,
            )

    @staticmethod
    def _require_draft(status: str) -> None:
        if status != EvaluationExperimentStatus.DRAFT:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_IMMUTABLE",
                "READY experiments are immutable.",
                409,
            )

    @staticmethod
    def _agent_integrity_error() -> AgentHubError:
        return AgentHubError(
            "EVALUATION_AGENT_VERSION_INTEGRITY_ERROR",
            "The AgentVersion reproducibility record is invalid.",
            409,
        )

    @staticmethod
    def _required_text(value: str, field: str, *, code: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise AgentHubError(code, f"{field} is required.", 422)
        return normalized

    def _require_read(self, context: WorkspaceExecutionContext) -> None:
        if (
            EVALUATION_READ not in context.permissions
            and "workspace_read" not in context.permissions
        ):
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except ValueError:
            raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None

    @staticmethod
    def _user_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            if context.user_id is None:
                raise ValueError
            return UUID(context.user_id)
        except ValueError:
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None

    @staticmethod
    def _not_found(code: str, message: str) -> NoReturn:
        raise AgentHubError(code, message, 404)


__all__ = ["ExperimentService"]
