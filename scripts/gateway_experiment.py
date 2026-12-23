"""Queue one local 60-case HOLDOUT experiment, with no inference or cancellation.

Only call bind in a migrated, isolated loopback lab. The caller attests the
manifest-to-input linkage; a separate ordered rows digest freezes the actual
inputs. FAILURE is the platform's terminal-state evaluator: task_success means
SUCCEEDED without an error, never answer correctness. AgentRuntimeEvaluationDriver
passes scenario verbatim. Grade AgentRun.final_output separately via the case's
agent_run_id, never from observation hashes or the publication receipt.
"""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select

from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.control_plane.models import User, Workspace
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    EvaluationHoldoutBudget,
)
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
)
from packages.evaluation.service import EvaluationDatasetService

_PROVIDER = "openai-compatible"
_MODEL = "deepseek-v4.1-flash-1214"
_BUDGET = {"holdout_max_exposures": 1, "max_concurrency": 3, "max_wall_seconds": 1600}


def _items(rows, manifest_hash):
    if type(rows) is not list or len(rows) != 60:
        raise ValueError("Expected exactly 60 cases")
    items = []
    keys, questions = set(), set()
    for ordinal, row in enumerate(rows):
        if (
            type(row) is not dict
            or row.keys() != {"id", "question"}
            or any(type(v) is not str or not v.strip() for v in row.values())
            or row["id"] != row["id"].strip()
            or len(row["id"]) > 200
            or row["id"] in keys
            or row["question"].strip() in questions
        ):
            raise ValueError("Invalid or duplicate gateway case")
        keys.add(row["id"])
        questions.add(row["question"].strip())
        items.append(
            dict(
                case_key=row["id"],
                split="HOLDOUT",
                category="FAILURE",
                input={"scenario": row["question"]},
                expected={"status": "SUCCEEDED", "failure_code": None},
                tags=["gateway", "execution-only"],
                source_provenance={
                    "source_kind": "gateway-manifest",
                    "source_id": row["id"],
                    "manifest_hash": manifest_hash,
                },
                ordinal=ordinal,
            )
        )
    return items


async def bind(factory, identity, manifest_hash, rows, build) -> dict:
    """Publish through the normal services; commit the exposure and run together."""
    engine = factory.kw["bind"]
    url = engine.url
    if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or "host" in url.query:
        raise ValueError("Isolated loopback PostgreSQL required")
    if not re.fullmatch("[0-9a-f]{64}", manifest_hash) or not re.fullmatch("[0-9a-f]{40}", build):
        raise ValueError("Invalid manifest or build digest")
    items = _items(rows, manifest_hash)
    metadata = dict(
        manifest_hash=manifest_hash,
        rows_hash=canonical_json_hash(rows),
        grading="independent",
        task_success_scope="execution_only",
    )
    workspace = UUID(str(identity["workspace_id"]))
    actor = UUID(str(identity["actor_id"]))
    principal = PrincipalContext(user_id=str(actor), request_id=str(uuid4()), trace_id=str(uuid4()))
    # Service commits release only savepoints. The workspace lock serializes
    # duplicate detection even when two callers arrive before dataset creation.
    async with engine.begin() as conn:
        async with factory(bind=conn, join_transaction_mode="create_savepoint") as session:
            if not await session.scalar(select(User.is_active).where(User.id == actor)):
                raise ValueError("Inactive experiment actor")
            access = await TenantService().get_workspace_access(
                session, principal=principal, workspace_id=workspace
            )
            await session.execute(
                select(Workspace.id).where(Workspace.id == workspace).with_for_update()
            )
            version = await session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == workspace,
                    AgentVersion.agent_id == UUID(str(identity["agent_id"])),
                    AgentVersion.id == UUID(str(identity["version_id"])),
                )
            )
            if version is None or version.resolved_spec_hash != identity["spec_hash"]:
                raise ValueError("Invalid gateway publication pin")
            frozen = verified_agent_spec(version)
            plan = frozen.model_plan
            if (
                plan.primary.provider != _PROVIDER
                or plan.primary.model != _MODEL
                or plan.primary.capabilities.gateway_adapter != "native"
                or plan.fallbacks
                or plan.retry_policy.max_attempts != 1
                or frozen.knowledge_bindings
                or frozen.wiki_binding
                or frozen.worker_model_plan
                or frozen.memory_extractor
                or version.resolved_spec["tools"]
                or any(frozen.runtime.get("memory", {}).values())
                or frozen.runtime.get("summary_policy")
            ):
                raise ValueError("Expected native single-attempt text-only publication")
            return await _publish(
                session, access.context, workspace, version, metadata, items, build
            )


async def _publish(session, ctx, workspace, agent, metadata, items, build):
    name = "gateway-holdout-" + metadata["manifest_hash"]
    if (
        await session.scalar(
            select(EvaluationDataset.id).where(
                EvaluationDataset.workspace_id == workspace, EvaluationDataset.name == name
            )
        )
        is not None
    ):
        raise ValueError("Gateway manifest already bound")

    datasets = EvaluationDatasetService()
    dataset = await datasets.create_dataset(session, context=ctx, name=name)
    version = await datasets.create_version(
        session, context=ctx, dataset_id=dataset.id, items=items
    )
    version = await datasets.publish_version(
        session, context=ctx, dataset_id=dataset.id, version_id=version.id
    )
    pricing = await datasets.create_pricing_snapshot(
        session,
        context=ctx,
        name="Gateway Flash CNY per million",
        provider=_PROVIDER,
        model=_MODEL,
        currency="CNY",
        input_price_per_1m=2,
        output_price_per_1m=8,
        cached_input_price_per_1m=2,
        effective_at=datetime.now(UTC),
        source_note="Local evaluation tariff, no cache discount.",
    )
    service = ExperimentService(StaticBuildIdentityProvider(build))
    experiment = await service.create_experiment(
        session,
        context=ctx,
        name=name,
        description="Execution success only. Answer quality requires independent grading.",
        dataset_version_id=version.id,
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        repetitions=1,
        budget_policy=dict(_BUDGET),
    )
    variant = await service.add_variant(
        session,
        context=ctx,
        experiment_id=experiment.id,
        label="gateway-native",
        agent_version_id=agent.id,
        pricing_snapshot_id=pricing.id,
        ordinal=0,
        variant_metadata=metadata,
    )
    experiment = await service.finalize_experiment(
        session, context=ctx, experiment_id=experiment.id
    )
    run, index = await service.create_run(session, context=ctx, experiment_id=experiment.id)
    exposure = (
        await session.scalars(
            select(EvaluationExperimentHoldoutExposure).where(
                EvaluationExperimentHoldoutExposure.workspace_id == workspace,
                EvaluationExperimentHoldoutExposure.dataset_version_id == version.id,
                EvaluationExperimentHoldoutExposure.experiment_run_id == run.id,
            )
        )
    ).one()
    budget = (
        await session.scalars(
            select(EvaluationHoldoutBudget).where(
                EvaluationHoldoutBudget.workspace_id == workspace,
                EvaluationHoldoutBudget.dataset_version_id == version.id,
                EvaluationHoldoutBudget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
    ).one()
    cases = await session.scalar(
        select(func.count())
        .select_from(EvaluationExperimentCaseResult)
        .where(EvaluationExperimentCaseResult.experiment_run_id == run.id)
    )
    if not (
        index == exposure.exposure_index == budget.used_exposures == budget.max_exposures == 1
        and version.status == "PUBLISHED"
        and experiment.status == "READY"
        and run.status == "QUEUED"
        and cases == 0
        and run.repetitions == 1
        and run.git_commit == build
        and run.budget_policy == _BUDGET
        and variant.resolved_spec_hash == agent.resolved_spec_hash
        and not variant.effective_knowledge_snapshots
        and not variant.effective_wiki_publications
    ):
        raise ValueError("Incomplete gateway experiment binding")
    return dict(
        **metadata,
        workspace_id=str(workspace),
        dataset_id=str(dataset.id),
        dataset_version_id=str(version.id),
        dataset_hash=version.content_hash,
        schema_version=version.schema_version,
        dataset_status=version.status,
        count=len(items),
        experiment_id=str(experiment.id),
        experiment_hash=experiment.spec_hash,
        experiment_status=experiment.status,
        split=run.split,
        purpose=run.purpose,
        build=run.git_commit,
        evaluator_hash=canonical_json_hash(experiment.evaluator_manifest),
        variant_id=str(variant.id),
        variant_hash=variant.variant_hash,
        agent_version_id=str(agent.id),
        resolved_spec_hash=variant.resolved_spec_hash,
        pricing_snapshot_id=str(pricing.id),
        pricing_hash=pricing.content_hash,
        run_id=str(run.id),
        run_status=run.status,
        platform_case_results=cases,
        exposure_id=str(exposure.id),
        exposure_index=index,
        exposed_at=exposure.created_at.isoformat(),
        budget_id=str(budget.id),
        used_exposures=budget.used_exposures,
        max_exposures=budget.max_exposures,
    )
