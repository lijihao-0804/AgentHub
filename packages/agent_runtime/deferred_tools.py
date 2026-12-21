"""A Run-local view of already verified and authorized tool revisions."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from packages.core.errors.exceptions import AgentHubError
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolRisk,
    ToolSourceKind,
)

SEARCH_TOOLS = "search_tools"
_REVISION = UUID("00000000-0000-0000-0000-00000000a004")
_PAGE = 3


def partition_catalog(
    catalog: dict[str, ToolDefinition], runtime: Mapping[str, Any]
) -> tuple[dict[str, ToolDefinition], dict[str, ToolDefinition]]:
    threshold = runtime.get("deferred_tool_threshold")
    if threshold is None or len(catalog) <= threshold:
        return catalog, {}
    deferred = {k: v for k, v in catalog.items() if v.source_kind == ToolSourceKind.MCP}
    if len(deferred) < 2:
        return catalog, {}
    if SEARCH_TOOLS in catalog:
        raise AgentHubError("DUPLICATE_TOOL_IDENTITY", "Tool search name conflict.", 422)
    core = {k: v for k, v in catalog.items() if k not in deferred}
    core[SEARCH_TOOLS] = ToolDefinition(
        identity=SEARCH_TOOLS,
        revision_id=_REVISION,
        spec_hash="builtin:search_tools:v1",
        description=(
            "Find additional published tools by name or purpose. Use * to list. "
            "The next round exposes up to three matches in place of earlier matches. "
            "Search once per round. Use the returned offset to continue."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 128},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
        effect=ToolEffect.READ,
        risk_level=ToolRisk.LOW,
        approval_policy=ToolApprovalPolicy.NEVER,
        timeout_seconds=5,
        source_kind=ToolSourceKind.BUILTIN,
    )
    return core, deferred


def is_tool_search(state, name: str) -> bool:
    if name != SEARCH_TOOLS or not state.get("deferred_tools"):
        return False
    definition = state["tool_definitions"].get(name)
    return (
        isinstance(definition, ToolDefinition)
        and definition.source_kind == ToolSourceKind.BUILTIN
        and definition.revision_id == _REVISION
    )


def search_catalog(state, arguments: Mapping[str, Any]) -> tuple[ToolResult, dict]:
    query = arguments.get("query")
    offset = arguments.get("offset", 0)
    catalog = state["deferred_tools"]
    if (
        set(arguments) - {"query", "offset"}
        or not isinstance(query, str)
        or not query.strip()
        or len(query) > 128
        or type(offset) is not int
        or not 0 <= offset <= len(catalog)
    ):
        return ToolResult.failure("TOOL_ARGUMENT_INVALID", "Invalid tool search."), {}
    query = query.strip().casefold()
    ranked = []
    for name, tool in catalog.items():
        key = name.casefold()
        description = tool.description[:2048].casefold()
        score = sum(3 if word in key else int(word in description) for word in query.split())
        if score or query == "*":
            ranked.append((key != query, -score, name))
    matches = [name for _, _, name in sorted(ranked)[offset : offset + _PAGE]]
    visible = {k: v for k, v in state["tool_definitions"].items() if k not in catalog}
    visible.update({name: catalog[name] for name in matches})
    end = offset + len(matches)
    result = ToolResult.success(
        {
            "tools": [{"name": name, "effect": catalog[name].effect.value} for name in matches],
            "next_offset": end if end < len(ranked) else None,
        }
    )
    return result, {"tool_definitions": visible}
