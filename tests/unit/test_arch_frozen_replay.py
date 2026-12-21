"""Exercise the graph's actual pinned interrupt and the second pre-consumption check."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.runtime_service import AgentRunService
from packages.approvals.completed_checkpoint import frozen_sources_match
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_rt06_approval_graph import Round


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,key",
    [
        ("effective_knowledge_snapshots", "snapshot_hash"),
        ("effective_wiki_publications", "publication_hash"),
    ],
)
async def test_changed_interrupt_cannot_substitute_a_source(field, key):
    case = Round()
    await case.start()
    active = next(iter(case.rows.values()))
    active.decision_status = "APPROVED"
    case.run.thread_id = None
    case.run.waiting_approval_id = active.id
    head = await case.saver.aget_tuple(case.config)
    state = head.checkpoint["channel_values"]

    @asynccontextmanager
    async def saver():
        yield SimpleNamespace(aget_tuple=AsyncMock(return_value=head))

    adapter = LangGraphCheckpointAdapter("unused")
    adapter.checkpointer = saver
    case.service.checkpoint_adapter = adapter
    validate = case.service._validate_resume_checkpoint
    assert frozen_sources_match(case.run, state)
    setattr(case.run, field, [{key: "frozen"}])
    state.pop(field, None)
    assert await validate(case.run, active) == ("APPROVAL_CHECKPOINT_INVALID", None)
    state[field] = [{key: "frozen"}]
    assert (await validate(case.run, active))[0] is None
    state[field] = [{key: "substituted"}]
    assert await validate(case.run, active) == ("APPROVAL_CHECKPOINT_INVALID", None)
    with pytest.raises(AgentHubError) as exc:
        await case.service._approval_resume_payload(case.run, active, head)
    assert exc.value.code == "APPROVAL_RESUME_MISMATCH"
    case.service.approval_service.claim_execution.assert_not_awaited()


@pytest.mark.asyncio
async def test_conflicting_aliases_cannot_select_a_different_frozen_snapshot():
    session = AsyncMock()
    kb = uuid4()
    spec = SimpleNamespace(
        knowledge_bindings=[SimpleNamespace(knowledge_base_id=kb, binding_mode="LATEST")]
    )
    item = dict(
        knowledge_base_id=str(kb),
        binding_mode="LATEST",
        snapshot_id=str(uuid4()),
        snapshot_content_hash="original",
        snapshot_hash="other",
    )
    overrides = SimpleNamespace(effective_knowledge_snapshots=(item,))
    validate = AgentRunService._validate_frozen_execution_snapshots
    context = SimpleNamespace(workspace_id=str(uuid4()))
    with pytest.raises(AgentHubError) as exc:
        await validate(None, session, context, spec, overrides)
    assert exc.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
    session.scalar.assert_not_awaited()
    session.scalar.return_value = SimpleNamespace(content_hash="original")
    del item["snapshot_hash"]
    sources = await validate(None, session, context, spec, overrides)
    assert sources[0]["snapshot_hash"] == "original"
    session.scalar.assert_awaited_once()
