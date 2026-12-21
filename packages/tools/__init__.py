"""Tool governance and the M4-B READ runtime boundary."""

from typing import TYPE_CHECKING

from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolResult,
    ToolResultStatus,
    ToolRisk,
    ToolSourceKind,
)

if TYPE_CHECKING:
    from packages.tools.actions import (
        ActionExecutionResult,
        ActionExecutionStatus,
        ActionRegistry,
        ActionRuntime,
    )
    from packages.tools.runtime import ToolRuntime


def __getattr__(name: str):
    """Keep service imports out of contract and model initialization."""
    if name in {
        "ActionExecutionResult",
        "ActionExecutionStatus",
        "ActionRegistry",
        "ActionRuntime",
    }:
        from packages.tools import actions

        return getattr(actions, name)
    if name == "ToolRuntime":
        from packages.tools.runtime import ToolRuntime

        return ToolRuntime
    raise AttributeError(name)


__all__ = [
    "ToolApprovalPolicy",
    "ToolDefinition",
    "ToolEffect",
    "ToolExecutionContext",
    "ToolResult",
    "ToolResultStatus",
    "ToolRisk",
    "ToolRuntime",
    "ToolSourceKind",
    "ActionExecutionResult",
    "ActionExecutionStatus",
    "ActionRegistry",
    "ActionRuntime",
]
