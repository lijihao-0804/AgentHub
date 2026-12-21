"""Fault injection after experiment finalization using only the synthetic DEV fixture."""

from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.models import EvaluationExperimentVariant as Variant
from packages.evaluation.runner import ExperimentRunner
from packages.knowledge.models import KnowledgeSnapshot, KnowledgeSnapshotItem
from tests.integration import test_eval_p1_factorial as factorial

db_factory = factorial.db_factory
migrated_database = factorial.migrated_database
pytestmark = factorial.pytestmark


@pytest.mark.parametrize("closed", [False, True])
async def test_parent_definition_and_retired_membership_are_rechecked(db_factory, closed):
    _, runs = await factorial._prepare(
        db_factory, factorial._groups()[:1], factorial._Index(), closed=closed
    )
    run, variants = next(
        (run, variants)
        for run, variants in runs
        if any(revision == 1 for _, revision, _ in variants.values())
    )
    first = next(v for p, r, v in variants.values() if p == "base" and r == 1)
    (snapshot,) = first.effective_knowledge_snapshots
    sid = UUID(snapshot["snapshot_id"])
    lifecycle = InteractiveLifecycle(db_factory)
    async with db_factory() as session:
        await ExperimentRunner(db_factory).prepare_run(session, run_id=run.id)
        case = await session.scalar(
            select(Case).where(
                Case.experiment_run_id == run.id, Case.experiment_variant_id == first.id
            )
        )

        async def load():
            return await lifecycle._case_variant(session, workspace_id=run.workspace_id, case=case)

        # LATEST has moved. The original snapshot remains the only accepted one.
        assert (await load()).effective_knowledge_snapshots == [snapshot]
        with pytest.raises(AgentHubError) as error:
            await lifecycle._case_variant(session, workspace_id=uuid4(), case=case)
        assert error.value.code == "INTERACTIVE_CASE_VARIANT_MISSING"

        for field, value in (
            ("binding_mode", "PINNED"),
            ("knowledge_base_id", str(uuid4())),
            ("snapshot_id", str(uuid4())),
            ("snapshot_content_hash", "0" * 64),
        ):
            with pytest.raises(AgentHubError) as error:
                async with session.begin_nested():
                    await session.execute(
                        update(Variant)
                        .where(Variant.id == first.id)
                        .values(effective_knowledge_snapshots=[{**snapshot, field: value}])
                    )
                    await load()
            assert error.value.code == "INTERACTIVE_AGENT_RUN_BINDING_INVALID"

        # Even consistently substituted JSON in both tables must not supersede the Run hash.
        exp = await session.get(factorial.EvaluationExperiment, run.experiment_id)
        spec = deepcopy(exp.spec_json)
        next(x for x in spec["variants"] if x["ordinal"] == first.ordinal)[
            "knowledge_snapshots"
        ] = []
        with pytest.raises(AgentHubError) as error:
            async with session.begin_nested():
                exp.spec_json = spec
                await session.execute(
                    update(Variant)
                    .where(Variant.id == first.id)
                    .values(effective_knowledge_snapshots=[])
                )
                await session.flush()
                await load()
        assert error.value.code == "INTERACTIVE_AGENT_RUN_BINDING_INVALID"

        with pytest.raises(AgentHubError) as error:
            async with session.begin_nested():
                await session.execute(
                    update(KnowledgeSnapshot)
                    .where(KnowledgeSnapshot.id == sid)
                    .values(content_hash="0" * 64)
                )
                await load()
        assert error.value.code == "INTERACTIVE_AGENT_RUN_BINDING_INVALID"

        with pytest.raises(AgentHubError) as error:
            async with session.begin_nested():
                await session.execute(
                    delete(KnowledgeSnapshotItem).where(KnowledgeSnapshotItem.snapshot_id == sid)
                )
                await load()
        assert error.value.code == "KNOWLEDGE_SNAPSHOT_INCONSISTENT"
        assert (await load()).effective_knowledge_snapshots == [snapshot]
