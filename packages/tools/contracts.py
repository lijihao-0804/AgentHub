"""Provider-neutral contracts for the M4-B read tool runtime."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.contracts import ResolvedModelExecutionPlan, ResolvedModelGenerator

SelectorBinding = (
    tuple[ResolvedModelGenerator, ResolvedModelExecutionPlan]
    | tuple[ResolvedModelGenerator, ResolvedModelExecutionPlan, Mapping[str, Any]]
)


class ToolSessionFactory(Protocol):
    """Minimal dependency contract for a builtin's short-lived DB scope."""

    def __call__(self) -> AbstractAsyncContextManager[Any]: ...


class ToolEffect(StrEnum):
    READ = "READ"
    WRITE = "WRITE"


class ToolRisk(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class ToolApprovalPolicy(StrEnum):
    NEVER = "NEVER"
    ALWAYS = "ALWAYS"


class ToolResultStatus(StrEnum):
    SUCCESS = "SUCCESS"
    ERROR = "ERROR"


class ToolSourceKind(StrEnum):
    """Where the executable body of a tool lives.

    This is orthogonal to governance. A tool's effect, risk level and approval
    policy are decided by the workspace operator and enforced by ToolPolicy
    regardless of source; the source only decides who is asked to run it.
    """

    BUILTIN = "BUILTIN"
    MCP = "MCP"


@dataclass(frozen=True)
class ToolDefinition:
    """The executable projection of one hash-verified published ToolRevision."""

    identity: str
    revision_id: UUID
    spec_hash: str
    description: str
    input_schema: dict[str, Any]
    effect: ToolEffect
    risk_level: ToolRisk
    approval_policy: ToolApprovalPolicy
    timeout_seconds: int
    snapshot_refs: tuple[dict[str, str], ...] = ()
    retrieval_config: dict[str, Any] = field(default_factory=dict)
    source_kind: ToolSourceKind = ToolSourceKind.BUILTIN
    mcp_connection_id: UUID | None = None
    mcp_tool_name: str | None = None
    mcp_output_schema: dict[str, Any] | None = None
    # The version's frozen Wiki binding (publication id + hash + knowledge
    # base), present only when the version actually binds a Wiki. The handler
    # verifies the live publication against this and fails closed on drift.
    wiki_binding: dict[str, str] | None = None


@dataclass(frozen=True)
class ToolExecutionContext:
    """Request and tenant context passed to a builtin handler.

    The handler receives the already-authorized workspace context. It never receives a
    caller-provided workspace identifier and must use this immutable scope for reads.
    """

    workspace_context: WorkspaceExecutionContext
    agent_version_id: UUID
    tool_call_id: str
    selector_binding: SelectorBinding | None = None
    seen_chunk_ids: frozenset[str] = frozenset()

    @property
    def workspace_id(self) -> str:
        return self.workspace_context.workspace_id

    @property
    def organization_id(self) -> str:
        return self.workspace_context.organization.organization_id

    @property
    def user_id(self) -> str | None:
        return self.workspace_context.user_id

    @property
    def request_id(self) -> str:
        return self.workspace_context.request_id


@dataclass(frozen=True)
class ToolResult:
    status: ToolResultStatus
    data: Any = None
    error_code: str | None = None
    safe_message: str | None = None
    data_trust: str = "UNTRUSTED"
    duration_ms: float = 0.0
    evidence_refs: tuple[dict[str, str], ...] = ()
    # Framework-only observations. Tool data may contain keys with these names,
    # but they remain untrusted data and are never copied into these fields.
    approval_decision: str | None = None
    approval_execution: str | None = None

    def __post_init__(self) -> None:
        if (self.approval_decision is None) != (self.approval_execution is None):
            raise ValueError("approval decision and execution facts must be provided together")

    @classmethod
    def success(
        cls,
        data: Any,
        *,
        duration_ms: float = 0.0,
        approval_decision: str | None = None,
        approval_execution: str | None = None,
    ) -> ToolResult:
        return cls(
            status=ToolResultStatus.SUCCESS,
            data=data,
            duration_ms=duration_ms,
            approval_decision=approval_decision,
            approval_execution=approval_execution,
        )

    @classmethod
    def failure(
        cls,
        error_code: str,
        safe_message: str,
        *,
        duration_ms: float = 0.0,
        approval_decision: str | None = None,
        approval_execution: str | None = None,
    ) -> ToolResult:
        return cls(
            status=ToolResultStatus.ERROR,
            error_code=error_code,
            safe_message=safe_message,
            duration_ms=duration_ms,
            approval_decision=approval_decision,
            approval_execution=approval_execution,
        )


__all__ = [
    "ToolApprovalPolicy",
    "ToolDefinition",
    "ToolEffect",
    "ToolExecutionContext",
    "ToolResult",
    "ToolResultStatus",
    "ToolRisk",
    "ToolSessionFactory",
    "ToolSourceKind",
]
