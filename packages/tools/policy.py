"""M4-B policy boundary: only low-risk approval-free reads auto-execute."""

from __future__ import annotations

from enum import StrEnum

from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)


class ToolPolicyDecision(StrEnum):
    ALLOW_AUTO = "ALLOW_AUTO"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"


class ToolPolicy:
    @staticmethod
    def requires_human(definition: ToolDefinition) -> bool:
        """Only HIGH-risk tools are permanently locked to mandatory human review.

        Effect and risk are separate dimensions: LOW/MEDIUM-risk MCP WRITE tools
        still go through the governed approval & execution-claim state machine,
        but may be delegated by the run actor's personal approval preference.
        """
        return definition.risk_level is ToolRisk.HIGH

    @staticmethod
    def decide(definition: ToolDefinition) -> ToolPolicyDecision:
        if (
            definition.effect is ToolEffect.READ
            and definition.approval_policy is ToolApprovalPolicy.NEVER
            and not ToolPolicy.requires_human(definition)
        ):
            return ToolPolicyDecision.ALLOW_AUTO
        return ToolPolicyDecision.REQUIRE_APPROVAL


__all__ = ["ToolPolicy", "ToolPolicyDecision"]
