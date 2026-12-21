"""Request and response contracts for remote MCP connections.

No response model here declares a secret field. That is the point of keeping
them in one small module: whether a token can escape is answerable by reading
this file, not by auditing every handler.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from packages.mcp.auth import McpContextPolicy
from packages.mcp.strategy import McpWriteStrategy

MAX_ENDPOINT_URL_LENGTH = 2048


class McpConnectionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    endpoint_url: str = Field(
        min_length=1,
        max_length=MAX_ENDPOINT_URL_LENGTH,
        description="HTTP(S) endpoint or a deployment-provisioned stdio://service-name.",
    )
    auth_header: str | None = Field(default=None, max_length=64)
    auth_type: Literal["NONE", "BEARER", "OAUTH2", "CUSTOM_HEADER"] = "NONE"
    # Write-only: accepted on create and rotate, never echoed back.
    secret: str | None = Field(default=None, min_length=1, max_length=8192)
    enabled: bool = True
    context_policy: McpContextPolicy = Field(default_factory=McpContextPolicy)
    write_strategy: McpWriteStrategy = Field(default_factory=McpWriteStrategy)


class McpConnectionPatchRequest(BaseModel):
    """Only mutable fields exist here.

    ``endpoint_url`` and ``auth_type`` are absent by design rather than
    ignored: with ``extra="forbid"`` an attempt to repoint a connection is a
    422, not a silently dropped field.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    context_policy: McpContextPolicy = Field(default_factory=McpContextPolicy)
    write_strategy: McpWriteStrategy = Field(default_factory=McpWriteStrategy)


class McpConnectionRotateSecretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: str = Field(min_length=1, max_length=8192)


class McpConnectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    workspace_id: UUID
    name: str
    endpoint_url: str
    auth_header: str | None = Field(default=None, max_length=64)
    auth_type: Literal["NONE", "BEARER", "OAUTH2", "CUSTOM_HEADER"]
    # Whether a token exists, never anything about what it is.
    secret_configured: bool
    enabled: bool
    context_policy: McpContextPolicy | None = None
    write_strategy: McpWriteStrategy = Field(default_factory=McpWriteStrategy)
    # Who pointed this workspace at that server. Every other resource in the
    # product answers that question and a remote endpoint is the one most worth
    # asking it about.
    created_by: UUID
    created_at: datetime
    updated_at: datetime


class McpConnectionTestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: UUID
    status: Literal["healthy", "unavailable"]
    failure_code: str | None
    latency_ms: int
    protocol_version: str | None
    server_name: str | None


class McpDiscoveredToolResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    # Carried verbatim from the server as information. Deliberately not mapped
    # to effect, risk level, approval policy or execution kind: those are
    # governance decisions, and 3A does not make them.
    remote_annotations: dict[str, bool] | None


class McpConnectionDiscoveryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: UUID
    protocol_version: str | None
    server_name: str | None
    tools: list[McpDiscoveredToolResponse]


class McpToolImportRequest(BaseModel):
    """Everything the operator decides when promoting a remote tool.

    What the tool *is* is deliberately absent: the schemas, the description and
    the remote name's existence are read from the server during the import, so
    nothing here can be used to give a tool a contract the server never agreed
    to. What remains is what only the workspace can answer — what to call it and
    how it will be governed.
    """

    model_config = ConfigDict(extra="forbid")

    remote_tool_name: str = Field(min_length=1, max_length=128)
    identity: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    effect: Literal["READ", "WRITE"]
    risk_level: Literal["LOW", "MEDIUM", "HIGH"]
    approval_policy: Literal["NEVER", "ALWAYS"]
    timeout_seconds: int | None = Field(default=None, ge=1, le=120)


class McpToolDiff(BaseModel):
    tool_id: UUID | None
    revision_id: UUID | None
    remote_tool_name: str
    remote_hash: str | None
    status: Literal["NEW", "MISSING", "CHANGED", "UNCHANGED"]
    changed_fields: list[Literal["description", "input_schema", "output_schema"]]


class McpSyncSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_id: UUID
    revision_id: UUID
    remote_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class McpSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selections: list[McpSyncSelection] = Field(min_length=1, max_length=100)


class McpSyncedTool(BaseModel):
    tool_id: UUID
    revision_id: UUID
    revision_number: int


__all__ = [
    "McpToolDiff",
    "McpSyncSelection",
    "McpSyncRequest",
    "McpSyncedTool",
    "McpConnectionCreateRequest",
    "McpConnectionDiscoveryResponse",
    "McpConnectionPatchRequest",
    "McpConnectionResponse",
    "McpConnectionRotateSecretRequest",
    "McpConnectionTestResponse",
    "McpDiscoveredToolResponse",
    "McpToolImportRequest",
]
