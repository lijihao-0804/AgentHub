"""Publish synthetic voice inputs and charge one real platform HOLDOUT exposure.

Call await bind(factory, identity, seal_id, exposed_rows, build) in the migrated
loopback PostgreSQL lab from scripts.voice_local. Pass root=ledger_root for a
checked SQLite handoff. Without root the caller attests the manifest-to-row link.
Keep that database or archive it
privately for audit. No schema setup, inference, rubric upload or score import.
The seeded fake Coach is the parent publication. Its zero-cost text tariff is
distinct from the external voice rates. Each expected answer is a rubric pointer,
never a reference answer. The platform run is cancelled before becoming visible.

External transaction recipe (service-level commits release only savepoints):
https://docs.sqlalchemy.org/en/20/orm/session_transaction.html#joining-a-session-into-an-external-transaction-such-as-for-test-suites
"""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select

from packages.control_plane.models import Workspace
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
from packages.voice import profile
from scripts.voice_holdout import _check, _digest, _snapshot, _text, audit


def _metadata(identity, manifest_hash, rows, build, root):
    metadata = dict(
        manifest_hash=manifest_hash,
        rows_hash=canonical_json_hash(rows),
        voice_profile_hash=profile.voice_profile_hash(),
        voice_pricing={"currency": "CNY", "rates": dict(profile.PRICES)},
        executor="external-voice",
        ledger_verified=root is not None,
    )
    if root is not None:
        events = audit(root, manifest_hash)
        _check(events.keys() == {"sealed", "exposed", "validated"})
        _check(events["validated"]["rows_hash"] == metadata["rows_hash"])
        manifest = events["sealed"]["manifest"]
        candidate = manifest["candidate"]
        _check(candidate["version"] == identity["version_id"] and candidate["build"] == build)
        _check(candidate["spec"] == identity["spec_hash"])
        _check(all(manifest[k] == v for k, v in _snapshot(candidate).items()))
        metadata.update(
            voice_knowledge_hash=manifest["knowledge_hash"],
            voice_pricing_hash=manifest["pricing_hash"],
            voice_evaluators=candidate["evaluators"],
            plan_hash=candidate["plan"],
        )
    return metadata


async def bind(factory, identity, manifest_hash, rows, build, *, root=None):
    """Use create_database's factory and voice_local.seed's identity. JSON receipt only."""
    engine = factory.kw["bind"]
    _check(engine.url.get_backend_name() == "postgresql" and engine.url.host == "127.0.0.1")
    _check(_digest(manifest_hash) and _text(build) and re.fullmatch("[0-9a-f]{40}", build))
    _check(type(rows) is list and rows)
    for row in rows:
        _check(
            type(row) is dict and row.keys() == {"id", "question"} and all(map(_text, row.values()))
        )
    _check(len({row["id"] for row in rows}) == len({row["question"] for row in rows}) == len(rows))
    metadata = _metadata(identity, manifest_hash, rows, build, root)
    items = [
        dict(
            case_key=row["id"],
            split="HOLDOUT",
            category="KNOWLEDGE_QA",
            input={"question": row["question"]},
            expected={"answer": "external-voice-rubric:" + manifest_hash, "citations": []},
            tags=["synthetic", "external-voice"],
            source_provenance={
                "source_kind": "synthetic",
                "source_id": row["id"],
                "manifest_hash": manifest_hash,
            },
            ordinal=index,
        )
        for index, row in enumerate(rows)
    ]
    async with engine.begin() as conn:
        async with factory(bind=conn, join_transaction_mode="create_savepoint") as session:
            return await _publish(session, identity, metadata, items, build)


async def _publish(session, identity, metadata, items, build):
    workspace = UUID(identity["workspace_id"])
    principal = PrincipalContext(
        user_id=identity["actor_id"], request_id=str(uuid4()), trace_id=str(uuid4())
    )
    access = await TenantService().get_workspace_access(
        session, principal=principal, workspace_id=workspace
    )
    ctx = access.context
    # Lock the tenant row across all service commits, including duplicate detection.
    await session.execute(select(Workspace.id).where(Workspace.id == workspace).with_for_update())
    name = "voice-holdout-" + metadata["manifest_hash"]
    exists = await session.scalar(
        select(EvaluationDataset.id).where(
            EvaluationDataset.workspace_id == workspace, EvaluationDataset.name == name
        )
    )
    if exists is not None:
        raise ValueError("Voice manifest already bound")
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
        name="Local fake parent only",
        provider="fake",
        model="voice-fake",
        currency="CNY",
        input_price_per_1m=0,
        output_price_per_1m=0,
        cached_input_price_per_1m=None,
        effective_at=datetime.now(UTC),
        source_note="No text execution. Voice rates in variant.",
    )
    service = ExperimentService(StaticBuildIdentityProvider(build))
    experiment = await service.create_experiment(
        session,
        context=ctx,
        name=name,
        description="Exposure only. External voice evaluation.",
        dataset_version_id=version.id,
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        budget_policy={"holdout_max_exposures": 1},
    )
    variant = await service.add_variant(
        session,
        context=ctx,
        experiment_id=experiment.id,
        label="voice-parent",
        agent_version_id=UUID(identity["version_id"]),
        pricing_snapshot_id=pricing.id,
        ordinal=0,
        variant_metadata=metadata,
    )
    _check(variant.resolved_spec_hash == identity["spec_hash"])
    experiment = await service.finalize_experiment(
        session, context=ctx, experiment_id=experiment.id
    )
    run, index = await service.create_run(session, context=ctx, experiment_id=experiment.id)
    run = await service.request_run_cancel(session, context=ctx, run_id=run.id)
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
    _check(index == exposure.exposure_index == budget.used_exposures == budget.max_exposures == 1)
    _check(run.status == "CANCELLED" and cases == 0 and version.status == "PUBLISHED")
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
        agent_version_id=str(variant.agent_version_id),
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
