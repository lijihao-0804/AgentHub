"""Exercise API validation, publication, tool resolution and actual per-hop search offline."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import AgentCreateRequest, RetrievalConfigRequest
from benchmarks.public_rag.consumer_replay import CONTEXT, KB, SNAPSHOT, WORKSPACE, _Session
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import AgentPublishService, _validate_retrieval_config
from packages.control_plane.product_control_plane import BUILTIN_TOOL_CATALOG
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.model_gateway.contracts import ModelResponse
from packages.tools.builtins.search_knowledge import search_knowledge
from packages.tools.runtime import PublishedToolResolver
from tests.unit.test_agent_publish import _agent, _profile
from tests.unit.test_complementary_evidence_set import sources
from tests.unit.test_complementary_search_product import fixture


async def _publish_and_bind(enabled):
    config = dict(
        retrieval_strategy="HYBRID_RERANK",
        evidence_set_selector="per_hop_rerank",
        context_budget_bytes=8192,
        candidate_top_k=20,
        final_top_k=2,
    )
    if enabled is not None:
        config["per_hop_complementary"] = enabled
    request = AgentCreateRequest(
        name="K5",
        system_prompt="Answer from evidence.",
        model_profile_id=uuid4(),
        retrieval_config=config,
    )
    agent = _agent(workspace_id=WORKSPACE, **request.model_dump(exclude_unset=True))
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=WORKSPACE)
    spec = dict(BUILTIN_TOOL_CATALOG["search_knowledge"], identity="search_knowledge")
    spec["kind"] = spec.pop("execution_kind")
    revision = SimpleNamespace(id=uuid4(), spec=spec, spec_hash=canonical_json_hash(spec))
    binding = dict(
        knowledge_base_id=str(KB),
        snapshot_id=str(SNAPSHOT),
        snapshot_hash="benchmark-binding",
        binding_mode="PINNED",
    )
    publisher = AgentPublishService()
    publisher._load_agent = AsyncMock(return_value=agent)
    publisher._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "deepseek"}))
    publisher._resolve_knowledge = AsyncMock(return_value=(binding,))
    publisher._resolve_wiki_binding = AsyncMock(return_value=None)
    publisher._resolve_tools = AsyncMock(
        return_value=(
            {
                "tool_revision_id": str(revision.id),
                "tool_spec_hash": revision.spec_hash,
                "effect": "READ",
                "risk_level": "LOW",
                "approval_policy": "NEVER",
            },
        )
    )
    principal = CONTEXT.organization.principal.model_copy(update={"user_id": str(uuid4())})
    context = CONTEXT.model_copy(
        update={
            "permissions": CONTEXT.permissions | {"agent_edit"},
            "organization": CONTEXT.organization.model_copy(update={"principal": principal}),
        }
    )
    session = Mock(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    session.add.side_effect = lambda version: setattr(version, "id", uuid4())
    published = await publisher.publish(session, context, agent.id)
    version = session.add.call_args.args[0]
    session.commit.assert_awaited_once()
    frozen = parse_frozen_agent_spec(version.resolved_spec, workspace_id=WORKSPACE)
    session.scalar.return_value = version
    revisions = Mock()
    revisions.scalars.return_value.all.return_value = [revision]
    session.execute = AsyncMock(return_value=revisions)
    tool = await PublishedToolResolver(session).resolve(
        workspace_id=WORKSPACE, agent_version_id=published.id, tool_identity="search_knowledge"
    )
    assert tool.retrieval_config.get("per_hop_complementary") is enabled
    return tool, frozen.model_plan


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True, None])
async def test_published_per_hop_calls_and_paired_order(enabled):
    tool, plan = await _publish_and_bind(enabled)
    ctx, _, base, gateway = fixture(opt_in=False)
    ctx = replace(ctx, selector_binding=(gateway, plan))
    base.reranker = SimpleNamespace(
        rerank=lambda question, _: (3, 2, 1) if question == "anchor" else (1, 2, 3)
    )
    gateway.generate_resolved.side_effect = [
        ModelResponse('["anchor","bridge"]', "deepseek", plan.primary.model),
        ModelResponse('{"selected_ids":[2,1]}', "deepseek", plan.primary.model),
    ]
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await search_knowledge(
            ctx, tool, {"query": "Which group?"}, _Session, retriever=base
        )
    expected = ["tier3_decomposition"]
    if enabled is not False:
        expected.append("complementary_selector")
    assert gateway.generate_resolved.await_count == len(expected)
    assert [entry["source"] for entry in ledger.records] == expected
    decomposition = gateway.generate_resolved.call_args_list[0].args[2]
    assert all(row.text not in repr(decomposition.messages) for row in sources())
    (receipt,) = result["evidence_selection"]
    assert receipt["order"] == "per_hop_rerank"
    assert receipt["status"] == ("direct" if enabled is False else "selected")
    # Hop order is 0, 2, 1. The selector chooses a subset in reverse reading order.
    indices = (0, 2) if enabled is False else (2, 1)
    rows = [sources()[i] for i in indices]
    assert [record["snippet"] for record in result["results"]] == [row.text for row in rows]
    assert [record["chunk_id"] for record in result["results"]] == [row.chunk_id for row in rows]
    assert result["evidence_refs"] == [
        dict(
            snapshot_id=str(SNAPSHOT),
            knowledge_base_id=str(KB),
            document_revision_id=row.document_revision_id,
            chunk_id=row.chunk_id,
        )
        for row in rows
    ]


def test_experimental_selector_stays_outside_api_and_publication():
    config = dict(
        evidence_set_selector="adaptive_complementary",
        context_budget_bytes=8192,
        candidate_top_k=20,
        retrieval_strategy="HYBRID_RERANK",
    )
    with pytest.raises(ValidationError):
        RetrievalConfigRequest(**config)
    with pytest.raises(AgentHubError) as error:
        _validate_retrieval_config(config)
    assert error.value.code == "INVALID_AGENT_CONFIG"
