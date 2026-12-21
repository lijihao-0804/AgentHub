"""Use only the caller's isolated, migrated PostgreSQL test database."""

import json
from copy import deepcopy

import pytest

from packages.agent_runtime.context.default_history import DEFAULT_SOURCES
from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.publish import ADAPTIVE_SPEC_SCHEMA_VERSION, SPEC_SCHEMA_VERSION
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.models import DocumentRevision
from packages.model_gateway.contracts import ModelResponse
from packages.wiki.service import WikiService
from tests.integration import test_history_rag_pipeline_m3 as pipeline

pytestmark = pipeline.pytestmark
factory = pipeline.factory


async def _default_case(factory, mode):
    case = await pipeline._rag_case(factory, mode)
    # The existing pipeline's "default" only switches the retrieval projection.
    # Its seed enables M3. Exercise both legacy and adaptive pre-M3 versions.
    async with factory() as session:
        version = await session.get(AgentVersion, case.base["version_id"])
        spec = deepcopy(version.resolved_spec)
        assert spec["runtime"].pop("history_policy") == "deterministic_history_v1"
        if mode == "default":
            spec["runtime"].pop("context_policy")
            spec["runtime"].pop("context_budget_sources")
            spec["spec_schema_version"] = SPEC_SCHEMA_VERSION
        else:
            spec["spec_schema_version"] = ADAPTIVE_SPEC_SCHEMA_VERSION
        version.spec_schema_version = spec["spec_schema_version"]
        version.resolved_spec = spec
        version.resolved_spec_hash = canonical_json_hash(spec)
        await session.commit()
    case.context = case.context.model_copy(
        update={"permissions": case.context.permissions | {"workspace_read"}}
    )
    return case


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "fault"),
    [
        ("default", "allowed"),
        ("default", "permission"),
        ("default", "revoked"),
        ("compact_v1", "allowed"),
        ("compact_v1", "deleted"),
        ("onyx_v1", "revoked"),
    ],
)
async def test_default_history_rechecks_sources_without_retaining_transcript(factory, mode, fault):
    case = await _default_case(factory, mode)
    first = await pipeline._submit(case, "Which source contains the answer?")
    assert first.status == "SUCCEEDED", first.failure_code
    assert len(case.gateway.requests) == 2 and len(case.queries) == 1
    assert first.thread_history_transcript is None
    proof = first.thread_history_evidence_registry[DEFAULT_SOURCES]
    assert proof["refs"] == [case.ref] and set(proof) == {"refs", "digest"}
    assert "source evidence" not in json.dumps(proof)

    context = case.context
    if fault == "permission":
        context = context.model_copy(
            update={"permissions": context.permissions - {"knowledge_run"}}
        )
    elif fault == "revoked":
        editor = context.model_copy(
            update={"permissions": context.permissions | {"knowledge_edit"}}
        )
        async with factory() as session:
            await WikiService().revoke_source(session, editor, case.kb.id, case.revision.id)
    elif fault == "deleted":
        async with factory() as session:
            revision = await session.get(DocumentRevision, case.revision.id)
            revision.lifecycle_status = "DELETED"
            await session.commit()

    async def answer_without_retrieving(context, plan, request):
        case.gateway.requests.append(request)
        return ModelResponse(content="ordinary response", provider="fake", model="fake")

    case.gateway.generate_resolved = answer_without_retrieving
    current = await pipeline._submit(case, "Continue.", context=context)
    assert current.status == "SUCCEEDED", current.failure_code
    assert len(case.gateway.requests) == 3 and len(case.queries) == 1
    assert current.thread_history_transcript is None
    messages = case.gateway.requests[-1].messages
    allowed = fault == "allowed"
    assert [m.content for m in messages[2:-1]] == (
        [first.input_text, first.final_output] if allowed else []
    )
    if allowed:
        assert current.thread_history_evidence_registry[DEFAULT_SOURCES]["refs"] == [case.ref]
    else:
        assert current.thread_history_evidence_registry is None

    graph = _AgentRunGraph(case.service, context, current)
    result = await graph._search_thread_history(
        {"query": "source", "mode": "keyword"},
        workspace_id=current.workspace_id,
        state={
            "run_id": str(current.id),
            "agent_version_id": str(current.agent_version_id),
            "runtime": {"memory": {"thread_history_search": True}},
            "tool_definitions": {THREAD_HISTORY_SEARCH: thread_history_search_definition()},
        },
    )
    assert result.data["match_count"] == int(allowed)
    ordinary = await case.service.thread_context_provider.conversation(
        workspace_id=current.workspace_id,
        thread_id=current.thread_id,
        before_run_id=current.id,
        max_turns=1,
    )
    assert ordinary.turns[0].final_output == first.final_output
