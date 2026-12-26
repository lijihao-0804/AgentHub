"""Offline publication policy, frozen version and builtin delivery checks."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from apps.api.schemas.agents import RetrievalConfigRequest
from benchmarks.public_rag.consumer_replay import WORKSPACE, _Session
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import _resolved_spec, _validate_retrieval_config
from packages.agent_runtime.rag_evidence import project_rag_evidence_payload
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.tools.builtins.search_knowledge import search_knowledge
from tests.unit.test_agent_publish import _agent, _profile, _snapshot
from tests.unit.test_complementary_search_product import fixture

DEPLOYMENT = SimpleNamespace(
    knowledge_embedding_model="BAAI/bge-m3",
    knowledge_reranker_model="BAAI/bge-reranker-v2-m3",
    knowledge_sparse_mode="log_tf",
)
CONFIG = {
    "retrieval_strategy": "HYBRID_RERANK",
    "evidence_set_selector": "anchored_per_hop",
    "final_top_k": 2,
    "candidate_top_k": 3,
    "context_budget_bytes": 8192,
}


def _published():
    config = RetrievalConfigRequest(**CONFIG).model_dump(exclude_unset=True)
    agent = _agent(workspace_id=WORKSPACE, retrieval_config=config)
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=WORKSPACE)
    return _resolved_spec(
        agent=agent,
        settings=DEPLOYMENT,
        model=((profile,), {profile.id: "offline"}),
        tools=(),
        snapshots=(_snapshot(),),
    )


@pytest.mark.parametrize(
    "invalid",
    [
        {"retrieval_strategy": "HYBRID"},
        {"context_budget_bytes": None},
        {"evidence_projection": "compact_v1"},
        {"per_hop_complementary": False},
        {"per_hop_complementary": True},
        {"candidate_top_k": 21},
        {"final_top_k": 4},
        {"rerank_method": "sentence_evidence_v1"},
    ],
)
def test_anchored_rejects_incompatible_publish_and_frozen_config(invalid):
    with pytest.raises(AgentHubError) as error:
        _validate_retrieval_config(CONFIG | invalid, settings=DEPLOYMENT)
    assert error.value.code == "INVALID_AGENT_CONFIG"
    spec = _published()
    spec["retrieval"].update(invalid)
    with pytest.raises(AgentHubError):
        parse_frozen_agent_spec(spec, workspace_id=WORKSPACE)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_anchored_builtin_delivers_paired_records_and_obeys_cost_guard(allowed):
    spec = _published()
    digest = canonical_json_hash(spec)
    parse_frozen_agent_spec(spec, workspace_id=WORKSPACE)
    assert canonical_json_hash(spec) == digest
    assert "per_hop_complementary" not in spec["retrieval"]
    assert "evidence_set_selector" not in _validate_retrieval_config({}, settings=DEPLOYMENT)
    ctx, tool, base, gateway = fixture('["policy","glossary"]', opt_in=False)
    tool = replace(tool, retrieval_config=spec["retrieval"])
    pool = base.retrieve_with_trace.return_value
    first, other, extra = pool.evidence
    repeat = replace(
        extra, document_id=first.document_id, document_revision_id=first.document_revision_id
    )
    base.retrieve_with_trace.return_value = replace(pool, evidence=(first, repeat, other))
    base.reranker = SimpleNamespace(rerank=lambda q, _: (3, 2, 1) if q == "policy" else (1, 2, 3))
    with capture_auxiliary_model_calls(allow_unpriced=allowed) as ledger:
        result = await search_knowledge(
            ctx, tool, {"query": "Compare sources", "limit": 10}, _Session, retriever=base
        )
    assert gateway.generate_resolved.await_count == int(allowed)
    assert [r["source"] for r in ledger.records] == (["tier3_decomposition"] if allowed else [])
    (receipt,) = result["evidence_selection"]
    assert receipt["selector"] == "anchored_per_hop"
    assert receipt["status"] == ("direct" if allowed else "fallback")
    delivered = project_rag_evidence_payload({"status": "SUCCESS", "data": result}, 8192)
    expected = [first, other if allowed else repeat]
    assert [r["snippet"] for r in delivered["data"]["results"]] == [e.text for e in expected]
    assert [r["chunk_id"] for r in delivered["data"]["evidence_refs"]] == [
        e.chunk_id for e in expected
    ]
