"""D04 v1 pins against persisted PostgreSQL snapshot membership."""

from uuid import uuid4

import pytest
from sqlalchemy import delete

from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.runtime_projection import AgentRunExecutionOverrides
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.knowledge.models import KnowledgeSnapshotItem
from tests.integration.test_m4a_publish import (
    create_base,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.unit.test_agent_publish import _agent, _spec

__all__ = ["db_factory", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
async def test_v1_fixed_snapshot_requires_workspace_and_original_members(db_factory):
    async with db_factory() as session:
        base = await create_base(session, f"v1-{uuid4()}")
        workspace = base["workspace_id"]
        ctx = base["context"]
        pin = base["snapshot"]
        assert pin.item_count == 1
        raw = _spec(_agent(workspace_id=workspace, model_profile_id=base["profile_id"]))
        raw.update(
            spec_schema_version=1,
            tools=[],
            retrieval={
                "knowledge_binding_mode": "PINNED",
                "knowledge_snapshot_ids": [str(pin.snapshot_id)],
                "knowledge_snapshots": [
                    {"snapshot_id": str(pin.snapshot_id), "snapshot_hash": pin.content_hash}
                ],
            },
        )
        spec = parse_frozen_agent_spec(raw, workspace_id=workspace)
        freeze = ExperimentService()._freeze_knowledge
        validate = AgentRunService(
            db_factory, summary_request_counter=None
        )._validate_frozen_execution_snapshots
        records = await freeze(session, ctx, workspace, raw)
        overrides = AgentRunExecutionOverrides.for_evaluation(records)
        assert records == [
            dict(
                knowledge_base_id=str(pin.knowledge_base_id),
                binding_mode="PINNED",
                snapshot_id=str(pin.snapshot_id),
                snapshot_content_hash=pin.content_hash,
            )
        ]
        assert await validate(session, ctx, spec, overrides) == [
            dict(
                knowledge_base_id=str(pin.knowledge_base_id),
                snapshot_id=str(pin.snapshot_id),
                snapshot_hash=pin.content_hash,
            )
        ]

        async def rejected(actor, workspace_id):
            with pytest.raises(AgentHubError) as exc:
                await freeze(session, actor, workspace_id, raw)
            assert exc.value.code == "EVALUATION_KNOWLEDGE_SNAPSHOT_INVALID"
            with pytest.raises(AgentHubError) as exc:
                await validate(session, actor, spec, overrides)
            assert exc.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"

        other = uuid4()
        await rejected(ctx.model_copy(update={"workspace_id": str(other)}), other)
        # Only the synthetic, uncommitted pin is changed. Keep its header hash intact.
        await session.execute(
            delete(KnowledgeSnapshotItem).where(
                KnowledgeSnapshotItem.workspace_id == workspace,
                KnowledgeSnapshotItem.snapshot_id == pin.snapshot_id,
            )
        )
        await rejected(ctx, workspace)
        await session.rollback()
