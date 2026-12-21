"""Admin-controlled MCP WRITE policy. Bind immutable revision IDs, never arbitrary URLs."""

from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import Tool, ToolRevision
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools.validation import validate_executable_tool_spec


class McpWriteStrategy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    forward_idempotency_key: StrictBool = False
    reconcile_tools: dict[UUID, UUID] = Field(
        default_factory=dict,
        max_length=64,
        description="WRITE revision UUID to same-connection LOW READ receipt revision UUID.",
    )

    @model_validator(mode="after")
    def check_bindings(self) -> Self:
        if self.reconcile_tools and (
            not self.forward_idempotency_key
            or self.reconcile_tools.keys() & set(self.reconcile_tools.values())
        ):
            raise ValueError("Receipt reads require key forwarding and distinct READ revisions.")
        return self


def _invalid() -> AgentHubError:
    return AgentHubError("MCP_STRATEGY_INVALID", "Invalid MCP receipt tool binding.", 422)


async def load_revision(
    session: AsyncSession, workspace_id: UUID, revision_id: UUID, *, read: bool
) -> dict[str, Any]:
    stmt = select(ToolRevision).where(
        ToolRevision.workspace_id == workspace_id, ToolRevision.id == revision_id
    )
    if read:
        stmt = stmt.join(Tool, Tool.id == ToolRevision.tool_id).where(
            Tool.workspace_id == workspace_id, Tool.enabled.is_(True)
        )
    row = await session.scalar(stmt)
    if row is None or canonical_json_hash(row.spec) != row.spec_hash:
        raise _invalid()
    spec = validate_executable_tool_spec(row.spec)
    if spec["kind"] != "mcp" or spec["effect"] != ("READ" if read else "WRITE"):
        raise _invalid()
    if read and (spec["risk_level"] != "LOW" or spec["approval_policy"] != "NEVER"):
        raise _invalid()
    return spec


def check_pair(connection_id: UUID, write: dict[str, Any], read: dict[str, Any]) -> None:
    if (
        write["mcp"]["connection_id"] != str(connection_id)
        or read["mcp"]["connection_id"] != str(connection_id)
        or write["mcp"]["tool_name"] == read["mcp"]["tool_name"]
    ):
        raise _invalid()


async def validate_registration(
    session: AsyncSession, workspace_id: UUID, connection_id: UUID, strategy: McpWriteStrategy
) -> None:
    for write_id, read_id in strategy.reconcile_tools.items():
        write = await load_revision(session, workspace_id, write_id, read=False)
        read = await load_revision(session, workspace_id, read_id, read=True)
        check_pair(connection_id, write, read)
