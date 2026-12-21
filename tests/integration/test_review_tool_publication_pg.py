"""Publish MCP revisions and exercise their frozen contracts without network I/O."""

from copy import deepcopy
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import select

from packages.agent_runtime.models import AgentTool, AgentVersion, Tool, ToolRevision
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.tool_revisions import ToolRevisionService
from packages.approvals.contracts import canonicalize_arguments
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.models import McpAuthType, McpConnection
from packages.tools.contracts import ToolSourceKind
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.integration.test_enhancement3bc_mcp_read_runtime import ENDPOINT, Remote, mcp_spec
from tests.integration.test_m4a_publish import TEST_DATABASE_URL, create_base
from tests.integration.test_m4a_publish import db_factory as db_factory
from tests.integration.test_m4a_publish import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Set AGENTHUB_TEST_DATABASE_URL"),
]

LOOKUP = "crm_lookup_customer"
OBJECT = {
    "type": "object",
    "properties": {"customer_ref": {"type": "string", "minLength": 1}},
    "required": ["customer_ref"],
}
CLOSED = {**OBJECT, "additionalProperties": False}


async def _bound_draft(session, schema, identity=LOOKUP):
    base = await create_base(
        session,
        uuid4().hex,
        capabilities={"tool_calling": True, "streaming": True, "max_context_tokens": 64_000},
        materialize_snapshot=False,
    )
    context = base["context"]
    connection = McpConnection(
        workspace_id=base["workspace_id"],
        name="Review CRM",
        endpoint_url=ENDPOINT,
        auth_type=McpAuthType.NONE,
        enabled=True,
        created_by=base["user_id"],
    )
    tool = Tool(workspace_id=base["workspace_id"], name="Customer lookup", enabled=True)
    session.add_all([connection, tool])
    await session.flush()
    revision = await ToolRevisionService().create_revision(
        session,
        context,
        tool_id=tool.id,
        spec=mcp_spec(connection.id, identity=identity, input_schema=deepcopy(schema)),
    )
    agent = await AgentPublishService().create_draft(
        session,
        context,
        name="Review CRM agent",
        system_prompt="Look up a customer.",
        model_profile_id=base["profile_id"],
    )
    session.add(
        AgentTool(
            workspace_id=base["workspace_id"],
            agent_id=agent.id,
            tool_id=tool.id,
            tool_revision_id=revision.id,
        )
    )
    await session.commit()
    return context, agent.id, revision.id


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(OBJECT, id="plain"),
        pytest.param(CLOSED, id="closed"),
        pytest.param({"$defs": {"args": CLOSED}, "$ref": "#/$defs/args"}, id="root-ref"),
        pytest.param({"allOf": [CLOSED]}, id="closed-allOf"),
        pytest.param(
            {
                "allOf": [
                    {"type": "object", "properties": OBJECT["properties"]},
                    {"required": ["customer_ref"]},
                ]
            },
            id="split-allOf",
        ),
    ],
)
async def test_published_read_contract_matches_model_and_approval(db_factory, schema):
    async with db_factory() as session:
        context, agent_id, revision_id = await _bound_draft(session, schema)
        published = await AgentPublishService().publish(session, context, agent_id)

    async with db_factory() as session:
        version = await session.get(AgentVersion, published.id)
        revision = await session.get(ToolRevision, revision_id)
        assert version.resolved_spec_hash == canonical_json_hash(version.resolved_spec)
        (binding,) = version.resolved_spec["tools"]
        assert binding["tool_revision_id"] == str(revision_id)
        assert binding["tool_spec_hash"] == revision.spec_hash == canonical_json_hash(revision.spec)
        assert revision.spec["input_schema"] == schema
        (definition,) = await PublishedToolResolver(session).list_definitions(
            workspace_id=version.workspace_id, agent_version_id=version.id
        )
        assert definition.source_kind is ToolSourceKind.MCP
        assert definition.revision_id == revision_id
        assert definition.spec_hash == revision.spec_hash
        assert definition.identity == LOOKUP

    (declaration,) = _AgentRunGraph._model_tool_definitions({LOOKUP: definition})
    assert declaration.name == LOOKUP
    assert declaration.parameters == definition.input_schema
    validator = Draft202012Validator(declaration.parameters)
    remote = Remote()
    runtime = ToolRuntime(
        session_factory=db_factory, mcp_handler=remote.executor(db_factory).execute_read
    )

    async def execute(arguments):
        return await runtime.execute(
            context=context,
            agent_version_id=published.id,
            tool_identity=LOOKUP,
            arguments=arguments,
            tool_call_id=f"review-{uuid4().hex}",
        )

    valid = {"customer_ref": "cust-1"}
    assert validator.is_valid(valid)
    assert canonicalize_arguments(valid, definition.input_schema) == (
        valid,
        canonical_json_hash(valid),
    )
    result = await execute(valid)
    assert result.status == "SUCCESS", result.error_code
    assert remote.seen_arguments == [valid]

    for invalid in ({**valid, "extra": True}, {}, {"customer_ref": ""}):
        assert not validator.is_valid(invalid)
        with pytest.raises(ValueError):
            canonicalize_arguments(invalid, definition.input_schema)
        assert (await execute(invalid)).error_code == "TOOL_ARGUMENT_INVALID"
    assert remote.call_count == 1


async def test_publish_rejects_mcp_shadowing_thread_history(db_factory):
    async with db_factory() as session:
        context, agent_id, _ = await _bound_draft(session, CLOSED, "search_thread_history")
        with pytest.raises(AgentHubError) as caught:
            await AgentPublishService().publish(session, context, agent_id)
        assert caught.value.status_code == 422
        assert caught.value.code == "DUPLICATE_TOOL_IDENTITY"

    async with db_factory() as session:
        assert (
            await session.scalar(select(AgentVersion.id).where(AgentVersion.agent_id == agent_id))
            is None
        )
