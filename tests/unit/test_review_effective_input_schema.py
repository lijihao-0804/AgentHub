"""T3: a frozen tool has one input contract at declaration, approval and dispatch."""

from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry

from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.tool_revisions import validate_tool_spec
from packages.approvals.contracts import canonicalize_arguments
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from packages.tools.validation import effective_input_schema, validate_executable_tool_spec
from tests.unit.test_enhancement3bc_mcp_tool_contract import mcp_spec
from tests.unit.test_published_tool_resolver import _Session, _spec, _version

QUERY = {"type": "string", "minLength": 2}
OBJECT = {"type": "object", "properties": {"query": QUERY}, "required": ["query"]}
COMPOSED = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$defs": {"base": OBJECT, "filter": {"properties": {"limit": {"type": "integer"}}}},
    "allOf": [
        {"$ref": "#/$defs/base"},
        {"properties": {"filters": {"type": "array", "items": {"$ref": "#/$defs/filter"}}}},
        {
            "properties": {
                "filters": {
                    "items": {
                        "properties": {"tag": {"enum": ["ok"]}, "limit": {"minimum": 1}},
                        "required": ["limit", "tag"],
                    }
                }
            }
        },
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [
        OBJECT,
        {**OBJECT, "additionalProperties": False},
        {**OBJECT, "additionalProperties": True},
        {"$defs": {"args": OBJECT}, "$ref": "#/$defs/args"},
        {"allOf": [OBJECT]},
        {"allOf": [{"properties": {"query": QUERY}}, {"required": ["query"]}]},
        COMPOSED,
    ],
)
async def test_same_contract_reaches_read_handler(schema):
    workspace, version_id, revision_id = uuid4(), uuid4(), uuid4()
    original = deepcopy(schema)
    spec = dict(_spec("calculator"), input_schema=schema)
    digest = canonical_json_hash(spec)
    assert validate_executable_tool_spec(mcp_spec(input_schema=schema))["input_schema"] == original
    version = _version(
        workspace,
        version_id,
        [{"tool_revision_id": str(revision_id), "tool_spec_hash": digest}],
        "",
    )
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    revision = SimpleNamespace(id=revision_id, spec=spec, spec_hash=digest)
    session = _Session(version, [revision])

    @asynccontextmanager
    async def factory():
        yield session

    (definition,) = await PublishedToolResolver(session).list_definitions(
        workspace_id=workspace, agent_version_id=version_id
    )
    (declaration,) = _AgentRunGraph._model_tool_definitions({"calculator": definition})
    effective = effective_input_schema(schema)
    assert effective == definition.input_schema == declaration.parameters
    assert effective_input_schema(effective) == effective
    validator = Draft202012Validator(declaration.parameters, registry=Registry())
    handler = AsyncMock(return_value={"ok": True})
    runtime = ToolRuntime(
        session_factory=factory, registry=ToolRegistry(handler_overrides={"calculator": handler})
    )

    async def execute(arguments):
        return await runtime.execute(
            context=SimpleNamespace(workspace_id=str(workspace), permissions={"tool_run"}),
            agent_version_id=version_id,
            tool_identity="calculator",
            arguments=arguments,
            tool_call_id="call",
        )

    valid = {"query": "ok"}
    invalid = [{}, {"query": "x"}, {"query": "ok", "extra": 1}]
    if schema == COMPOSED:
        valid["filters"] = [{"limit": 1, "tag": "ok"}]
        for item in ({"limit": 0}, {"limit": 1.5}, {"tag": "bad"}, {"extra": 1}):
            invalid.append({**valid, "filters": [{**valid["filters"][0], **item}]})
    assert validator.is_valid(valid)
    assert canonicalize_arguments(valid, schema) == (valid, canonical_json_hash(valid))
    assert (await execute(valid)).status.value == "SUCCESS"
    for args in invalid:
        assert not validator.is_valid(args)
        for contract in (schema, effective):
            with pytest.raises(ValueError):
                canonicalize_arguments(args, contract)
        assert (await execute(args)).error_code == "TOOL_ARGUMENT_INVALID"
    handler.assert_awaited_once()
    assert handler.await_args.args[1].input_schema == effective
    assert handler.await_args.args[2] == valid
    assert revision.spec["input_schema"] == original
    assert definition.spec_hash == canonical_json_hash(revision.spec) == digest


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array"},
        {"$ref": "#/$defs/absent"},
        {"$ref": "https://example.invalid/schema"},
        {"$defs": {"loop": {"$ref": "#/$defs/loop"}}, "$ref": "#/$defs/loop"},
        {"properties": {"inner": {"$ref": "#"}}},
        {"patternProperties": {"^x": {"type": "string"}}},
        {"type": "object", "additionalProperties": {"type": "string"}},
        {"properties": {"inner": {"additionalProperties": {"type": "integer"}}}},
        {"oneOf": [OBJECT, {"properties": {"different": {}}}]},
        {"allOf": [OBJECT, {"type": "string"}]},
        {"allOf": [OBJECT, {"additionalProperties": False}]},
    ],
)
def test_unclosable_schema_rejected_at_import_and_approval(schema):
    with pytest.raises(AgentHubError) as exc:
        validate_executable_tool_spec(mcp_spec(input_schema=schema))
    assert exc.value.code == "TOOL_REVISION_INVALID"
    with pytest.raises(ValueError, match="published input schema"):
        canonicalize_arguments({}, schema)


def test_reference_reuse_does_not_merge_sibling_whitelists_or_relax_closed_branch():
    schema = {
        "$defs": {"a/b": {"properties": {"x": {"type": "integer"}}}},
        "properties": {
            "left": {"$ref": "#/$defs/a~1b", "properties": {"y": {"type": "boolean"}}},
            "right": {"$ref": "#/$defs/a~1b"},
        },
        "anyOf": [{"required": ["left"]}, {"required": ["right"]}],
        "allOf": [{"properties": {"left": {}, "right": {}}, "additionalProperties": False}],
    }
    effective = effective_input_schema(schema)
    assert effective["$defs"] == schema["$defs"]
    validator = Draft202012Validator(effective, registry=Registry())
    assert validator.is_valid({"left": {"x": 1, "y": True}, "right": {"x": 2}})
    assert not validator.is_valid({"right": {"y": True}})
    assert not validator.is_valid({})
    assert not validator.is_valid({"left": {"x": "oops"}})


def test_original_closed_branch_still_excludes_fields_declared_by_another_branch():
    schema = {
        "allOf": [
            {**OBJECT, "additionalProperties": False},
            {"properties": {"other": {"type": "boolean"}}},
        ]
    }
    validator = Draft202012Validator(effective_input_schema(schema), registry=Registry())
    assert validator.is_valid({"query": "ok"})
    assert not validator.is_valid({"query": "ok", "other": True})


def test_local_mcp_catalog_imports_with_original_input_and_output_contracts():
    from apps.commerce_mcp import server as commerce
    from apps.literature_mcp import server as literature
    from apps.ops_mcp import server as ops
    from apps.warehouse_mcp import server as warehouse
    from scripts.bootstrap_local_mcp import LOCAL_MCP_CATALOG

    servers = {
        "commerce-mcp": commerce,
        "literature-mcp": literature,
        "ops-mcp": ops,
        "warehouse-mcp": warehouse,
    }
    for server in LOCAL_MCP_CATALOG:
        remote = {tool.name: tool for tool in servers[server.connection_name].TOOLS}
        for binding in server.tools:
            tool = remote[binding.remote_name]
            spec = mcp_spec(
                identity=binding.local_identity,
                description=tool.description or "",
                input_schema=tool.input_schema,
                effect=binding.effect,
                approval_policy=binding.approval_policy,
                risk_level=binding.risk_level,
                timeout_seconds=binding.timeout_seconds,
                mcp={
                    "connection_id": str(uuid4()),
                    "tool_name": tool.name,
                    "output_schema": tool.output_schema,
                },
            )
            original = deepcopy(spec)
            normalized = validate_executable_tool_spec(validate_tool_spec(spec))
            assert normalized == original, tool.name
            assert effective_input_schema(normalized["input_schema"]) == original["input_schema"], (
                tool.name
            )


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("search_europepmc", {"query": "test", "limit": 5}),
        ("search_papers", {"query": "test", "research_profile": "biomed"}),
        ("save_paper_to_library", {"paper_id": "openalex:W1", "research_profile": "biomed"}),
        ("verify_citations", {"citations": [{"title": "Test", "authors": ["A"]}]}),
    ],
)
def test_literature_arguments_keep_their_declared_fields(name, args):
    from apps.literature_mcp.server import TOOLS

    schema = next(tool.input_schema for tool in TOOLS if tool.name == name)
    assert canonicalize_arguments(args, schema) == (args, canonical_json_hash(args))
    invalid = deepcopy(args)
    target = invalid["citations"][0] if name == "verify_citations" else invalid
    target["extra"] = "unexpected"
    with pytest.raises(ValueError):
        canonicalize_arguments(invalid, schema)
