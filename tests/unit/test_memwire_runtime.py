"""Exercise the production memory boundary offline, including both replay formats."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps import agent_run_composition
from packages.agent_runtime.runtime import _AgentRunGraph
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.composition import RetrievalComponents
from packages.memory.store import SqlAlchemyMemoryStore
from tests.unit.test_b2_memory_snapshot_replay import _session_factory
from tests.unit.test_mem_p1a_governance import OfflineVectors, db  # noqa: F401
from tests.unit.test_memory_atomic_admission import _admit, _admitted_memory_items


@pytest.mark.asyncio
async def test_governed_hybrid_selection_and_replay(db):  # noqa: F811
    workspace, agent, owner = (db.keys[k] for k in ("workspace_id", "agent_id", "owner_user_id"))
    rule = db.add(
        "window seats only",
        "CONSTRAINT",
        None,
        condition="on duty",
        scope_tags=["work"],
        expires_at=datetime.now(UTC) + timedelta(days=2),
    )
    db.add("window family", scope_tags=["family"])
    db.add("window another user", owner=uuid4())
    db.add("window team fact", owner=None)
    db.add("window other workspace", owner=None, kind="CONSTRAINT").workspace_id = uuid4()
    db.add("window other agent", owner=None, kind="CONSTRAINT").agent_id = uuid4()
    vectors = OfflineVectors()
    graph = _AgentRunGraph.__new__(_AgentRunGraph)
    graph.service = SimpleNamespace(
        memory_selector=SqlAlchemyMemoryStore(db.factory, embedder=vectors),
        session_factory=_session_factory([]),
    )
    graph.context = db.context
    graph.run = SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace,
        created_by=owner,
        input_text="family travel",
        effective_memory_snapshot={},
    )
    spec = SimpleNamespace(
        runtime={
            "memory": {
                "long_term_memory": True,
                "selection_policy": "hybrid_v1",
                "scope": "USER",
                "active_scope_tags": ["work"],
            }
        }
    )

    async def prepare():
        return await graph._memories(spec, workspace_id=workspace, agent_id=agent)

    messages, metadata = await prepare()
    assert metadata["memory_selection"]["semantic_relevance"]
    assert vectors.seen == [rule.content]
    payload = json.loads(messages[0].content)
    (entry,) = payload["memories"]
    assert entry["id"] == str(rule.id)
    for marker in ("when: on duty", "valid_until:", "source: workspace constraint", rule.content):
        assert marker in entry["content"]
    assert _admitted_memory_items(_admit(payload, context=8192, memory_pool=2048)) == [entry]
    assert not _admitted_memory_items(_admit(payload, context=8192, memory_pool=10))
    assert (await prepare())[0] == messages
    del graph.run.effective_memory_snapshot["memory_content_hashes"]
    assert (await prepare())[0] == messages
    assert vectors.seen == [rule.content]

    for override in (
        {"user_id": str(uuid4())},
        {"workspace_id": str(uuid4())},
        {"permissions": {"workspace_read"}},
    ):
        graph.context = SimpleNamespace(**(vars(db.context) | override))
        with pytest.raises(AgentHubError) as error:
            await prepare()
        assert error.value.code == "AGENT_RUN_FORBIDDEN"


@pytest.mark.parametrize(
    "memory,history", [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.parametrize(
    "provider,local", [("local", True), ("local", False), ("openai_compatible", True)]
)
def test_embedding_opt_ins(monkeypatch, memory, history, provider, local):
    settings = Settings(testing=True).model_copy(
        update={
            "knowledge_embedding_provider": provider,
            "memory_semantic_enabled": memory,
            "thread_history_semantic_enabled": history,
        }
    )
    dense = BgeM3DenseEmbedder() if local else object()
    components = RetrievalComponents(
        dense=dense, sparse=object(), reranker=object(), index=object()
    )
    monkeypatch.setattr(
        agent_run_composition, "production_retrieval_components", lambda _: components
    )
    service = agent_run_composition.build_agent_run_service(
        settings, object(), memory_writer=object()
    )
    allowed = provider == "local" and local
    assert (service.memory_selector._semantic_scorer is not None) == (allowed and memory)
    assert (service.thread_context_provider._semantic_scorer is not None) == (allowed and history)
