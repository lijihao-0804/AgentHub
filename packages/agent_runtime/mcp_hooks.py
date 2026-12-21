"""Bridge one published MCP call to the graph's run-local CE-01 manifest."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from uuid import UUID

from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.mcp.responses import ArtifactSink, McpHooks, bind_hooks
from packages.tools.contracts import ToolResult, ToolSourceKind

MANIFEST_KEY = "_agenthub_mcp_artifacts_v1"


@contextmanager
def mcp_call_scope(graph, state, call) -> Iterator[dict[str, dict[str, Any]]]:
    """Keep hooks out of checkpoints, published arguments and pooled connections."""
    definition = state.get("tool_definitions", {}).get(call["name"])
    manifests: dict[str, dict[str, Any]] = {}
    if getattr(definition, "source_kind", None) is not ToolSourceKind.MCP:
        yield manifests
        return

    async def progress(value: float, total: float | None) -> None:
        await graph._emit(
            AgentEventType.TOOL_PROGRESS,
            {
                "tool_call_id": call["tool_call_id"],
                "tool_identity": call["name"],
                "progress": value,
                **({"total": total} if total is not None else {}),
            },
        )

    config = state.get("runtime", {}).get("tool_output_offload")
    sink = None
    if isinstance(config, Mapping) and config.get("enabled") is True:
        sink = mcp_artifact_sink(graph._tool_artifacts(), name=call["name"], manifests=manifests)
    with bind_hooks(
        McpHooks(UUID(str(graph.context.workspace_id)), definition.revision_id, progress, sink)
    ):
        yield manifests


def restore_mcp_result(state, call, result: ToolResult) -> ToolResult:
    """Recover trusted graph metadata when approval completion precedes checkpointing."""
    definition = state.get("tool_definitions", {}).get(call["name"])
    if (
        getattr(definition, "source_kind", None) is not ToolSourceKind.MCP
        or not isinstance(result.data, Mapping)
        or MANIFEST_KEY not in result.data
    ):
        return result
    # The adapter fixes the outer keys. Remote structured_content is never inspected.
    data = dict(result.data)
    manifests = data.pop(MANIFEST_KEY)
    state.setdefault("offloaded_tool_outputs", {}).update(manifests)
    return replace(result, data=data)


def mcp_artifact_sink(
    artifacts: RunToolArtifacts, *, name: str, manifests: dict[str, dict[str, Any]]
) -> ArtifactSink:
    """Bind trusted tool identity and a per-call manifest before dispatch."""

    async def stage(body: str) -> str:
        # Force staging even for tiny attachments. Discard the preview entirely.
        staged = await artifacts.stage(
            name=name,
            result=ToolResult.success(body),
            config={"threshold_bytes": 0},
            budget=4096,
            manifests=manifests,
        )
        if not staged or "artifact_ref" not in staged:
            raise ValueError("ARTIFACT_UNAVAILABLE")
        return staged["artifact_ref"]

    return stage
