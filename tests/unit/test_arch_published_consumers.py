"""D04: historical reads and the production checkpoint serialization boundary."""

from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from packages.agent_runtime.adapters.langgraph.checkpoint import _CHECKPOINT_MSGPACK_ALLOWLIST
from packages.agent_runtime.frozen import (
    FrozenKnowledgeBinding,
    FrozenWikiBinding,
    parse_frozen_agent_spec,
)
from packages.agent_runtime.runtime import AgentRunService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from tests.unit.test_agent_publish import _agent, _spec


@pytest.mark.asyncio
async def test_v1_without_kb_identity_replays_only_the_recorded_snapshot():
    agent = _agent()
    published = _spec(agent)
    refs = published["retrieval"]["knowledge_snapshots"]
    historical = {
        "spec_schema_version": 1,
        "model": published["model"],
        "prompt": {"system": agent.system_prompt, "version": 2},
        "retrieval": {"knowledge_snapshots": deepcopy(refs)},
        "tools": [],
    }
    original_hash = canonical_json_hash(historical)
    spec = parse_frozen_agent_spec(historical, workspace_id=agent.workspace_id)
    assert (spec.system_prompt, spec.prompt_version) == (agent.system_prompt, 2)
    assert spec.wiki_binding is None
    assert spec.knowledge_bindings == (
        FrozenKnowledgeBinding(
            None, "PINNED", UUID(refs[0]["snapshot_id"]), refs[0]["snapshot_hash"]
        ),
    )
    context = WorkspaceExecutionContext(
        workspace_id=str(agent.workspace_id),
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="legacy", trace_id="legacy"),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
    )
    # No session is available to resolve LATEST or consult a mutable KB.
    assert await AgentRunService._resolve_effective_snapshots(None, context, spec) == refs
    assert canonical_json_hash(historical) == original_hash


def test_checkpoint_preserves_frozen_binding_types_and_values():
    agent = _agent()
    published = _spec(agent)
    published["wiki_binding"] = {
        "schema_version": 1,
        "knowledge_base_id": str(uuid4()),
        "binding_mode": "LATEST",
        "wiki_publication_id": str(uuid4()),
        "publication_hash": "a" * 64,
    }
    spec = parse_frozen_agent_spec(published, workspace_id=agent.workspace_id)
    serde = JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_MSGPACK_ALLOWLIST)
    restored = serde.loads_typed(serde.dumps_typed(spec))
    assert (type(restored.knowledge_bindings[0]), type(restored.wiki_binding)) == (
        FrozenKnowledgeBinding,
        FrozenWikiBinding,
    )
    assert restored.knowledge_bindings[0] == spec.knowledge_bindings[0]
    assert restored.wiki_binding == spec.wiki_binding
