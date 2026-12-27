"""PostgreSQL publication through a real Run and the recorded model boundary."""

import hashlib
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentTool,
    AgentVersion,
    RunStep,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.product_control_plane import BUILTIN_TOOL_CATALOG
from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.contracts import VectorSearchHit
from packages.knowledge.models import DocumentChunk
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage
from packages.model_gateway.models import ModelProfile
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime
from tests.integration.test_m7b_experiments import db_factory, migrated_database, pytestmark
from tests.support.wiki import seed_wiki

__all__ = ["db_factory", "migrated_database", "pytestmark"]

QUESTION = "Compare retention policy and glossary."


class _Gateway:
    def __init__(self, local=False):
        self.local = local
        self.requests = []

    async def prepare_resolved(self, context, plan, request, *, operation):
        # SessionScopedModelGenerator prepares the auxiliary call before dispatch.
        assert operation == "generate"
        return self

    async def generate_resolved(self, context, plan, request):
        self.requests.append(request)
        calls = ()
        if len(self.requests) == 1:
            calls = (ModelToolCall("search_knowledge", {"query": QUESTION}, "compare"),)
            content = ""
        elif len(self.requests) == 2 and not self.local:
            assert "Split the question" in request.messages[0].content
            content = '["policy","glossary"]'
        else:
            content = "The policy and glossary differ."
        return ModelResponse(
            content=content,
            provider="fake",
            model=plan.primary.model,
            usage=ModelUsage(20, 5, 25),
            tool_calls=calls,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["anchored_per_hop", "entity_links_v1"])
async def test_published_anchored_per_hop_delivery(db_factory, selector):
    local = selector == "entity_links_v1"
    owner, kb, profile_id, revisions = await seed_wiki(db_factory)
    workspace = UUID(owner.workspace_id)
    async with db_factory() as session:
        profile = await session.get(ModelProfile, profile_id)
        profile.capabilities = {"tool_calling": True, "max_context_tokens": 16384}
        chunks = {
            row.document_revision_id: row
            for row in await session.scalars(
                select(DocumentChunk).where(DocumentChunk.document_revision_id.in_(revisions))
            )
        }
        policy, glossary = (chunks[key] for key in revisions)
        extra = "Policy appendix covers audit forms."
        appendix = DocumentChunk(
            chunk_id=uuid4().hex,
            workspace_id=workspace,
            knowledge_base_id=kb,
            document_id=policy.document_id,
            document_revision_id=policy.document_revision_id,
            ordinal=1,
            normalized_content_hash=hashlib.sha256(extra.encode()).hexdigest(),
            text=extra,
            locator={"type": "text_range", "char_start": 120, "char_end": 120 + len(extra)},
        )
        ids = [policy.chunk_id, appendix.chunk_id, glossary.chunk_id]
        expected = [policy.text, glossary.text]
        if local:
            for ordinal, phrase in enumerate(("Marble workshop.", "Lunch today."), start=2):
                extra_row = DocumentChunk(
                    chunk_id=uuid4().hex,
                    workspace_id=workspace,
                    knowledge_base_id=kb,
                    document_id=policy.document_id,
                    document_revision_id=policy.document_revision_id,
                    ordinal=ordinal,
                    normalized_content_hash=hashlib.sha256(phrase.encode()).hexdigest(),
                    text=phrase,
                    locator={
                        "type": "text_range",
                        "char_start": 100 * ordinal,
                        "char_end": 100 * ordinal + len(phrase),
                    },
                )
                session.add(extra_row)
                ids.insert(-1, extra_row.chunk_id)
        agent = Agent(
            workspace_id=workspace,
            name=f"anchors-{uuid4().hex}",
            system_prompt="Use both sources.",
            model_profile_id=profile_id,
            knowledge_binding_mode="LATEST",
            retrieval_config={
                "retrieval_strategy": "HYBRID_RERANK",
                "evidence_set_selector": selector,
                "candidate_top_k": 5 if local else 3,
                "final_top_k": 4 if local else 2,
                "context_budget_bytes": 8192,
            },
        )
        tool = Tool(workspace_id=workspace, name="search_knowledge", enabled=True)
        session.add_all([appendix, agent, tool])
        await session.flush()
        spec = dict(BUILTIN_TOOL_CATALOG[tool.name], identity=tool.name)
        spec["kind"] = spec.pop("execution_kind")
        revision = ToolRevision(
            workspace_id=workspace,
            tool_id=tool.id,
            revision_number=1,
            spec=spec,
            spec_hash=canonical_json_hash(spec),
            created_by=UUID(owner.user_id),
        )
        session.add(revision)
        await session.flush()
        session.add_all(
            [
                AgentTool(
                    workspace_id=workspace,
                    agent_id=agent.id,
                    tool_id=tool.id,
                    tool_revision_id=revision.id,
                ),
                AgentKnowledgeBinding(
                    workspace_id=workspace,
                    agent_id=agent.id,
                    knowledge_base_id=kb,
                    binding_mode="LATEST",
                ),
            ]
        )
        await session.commit()
        published = await AgentPublishService().publish(session, owner, agent.id)
        agent.retrieval_config = {}
        await session.commit()

    async with db_factory() as session:
        version = await session.get(AgentVersion, published.id)
        assert canonical_json_hash(version.resolved_spec) == published.resolved_spec_hash
        parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace)
        retrieval = version.resolved_spec["retrieval"]
        assert retrieval["evidence_set_selector"] == selector
        assert "per_hop_complementary" not in retrieval

    class Index:
        def dense_search(self, query, *, scope, limit):
            assert scope.workspace_id == str(workspace) and scope.knowledge_base_id == str(kb)
            assert set(scope.document_revision_ids) == set(map(str, revisions))
            return tuple(VectorSearchHit(k, 1.0, {"chunk_id": k}) for k in ids[:limit])

        sparse_search = dense_search

    class Reranker:
        def rerank(self, query, candidates):
            order = ids[::-1] if query == "glossary" else ids
            return tuple(3.0 - order.index(c.chunk_id) for c in candidates)

    reader = HybridKnowledgeRetriever(
        session_factory=db_factory,
        dense_embedder=DeterministicFakeDenseEmbedder(),
        sparse_encoder=DeterministicFakeSparseEncoder(),
        vector_index=Index(),
        reranker=Reranker(),
    )
    gateway = _Gateway(local)
    service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _: gateway,
        tool_runtime=ToolRuntime(
            session_factory=db_factory, registry=ToolRegistry(retriever=reader)
        ),
        **run_policies(),
    )
    result = await service.run(owner, agent_version_id=published.id, input_text=QUESTION)
    assert result.status == "SUCCEEDED", result.failure_code
    assert len(gateway.requests) == (2 if local else 3)
    (payload,) = [json.loads(m.content) for m in gateway.requests[-1].messages if m.role == "tool"]
    assert payload["evidence_format"] == "rag_records_v1"
    if local:
        delivered = payload["data"]["results"]
        assert len(delivered) == 4
        assert [delivered[0]["snippet"], delivered[-1]["snippet"]] == expected
    else:
        assert [r["snippet"] for r in payload["data"]["results"]] == expected
    refs = payload["data"]["evidence_refs"]
    if local:
        assert [refs[0]["chunk_id"], refs[-1]["chunk_id"]] == [ids[0], ids[-1]]
    else:
        assert [ref["chunk_id"] for ref in refs] == [ids[0], ids[2]]
    assert all(ref["knowledge_base_id"] == str(kb) for ref in refs)
    async with db_factory() as session:
        steps = list(
            await session.scalars(select(RunStep).where(RunStep.agent_run_id == result.run_id))
        )
        (selection,) = [s.safe_metadata for s in steps if s.kind == "EVIDENCE_SELECTION"]
        assert selection["selector"] == selector
        if local:
            assert selection["status"] == "selected" and selection["admitted_count"] == 4
            assert not any(s.kind == "AUXILIARY_MODEL" for s in steps)
            return
        assert selection["status"] == "direct" and selection["admitted_count"] == 2
        assert [s.safe_metadata["usage_source"] for s in steps if s.kind == "AUXILIARY_MODEL"] == [
            "tier3_decomposition"
        ]
