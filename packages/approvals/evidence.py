"""Approval-side contract for a single Run in the caller's transaction."""

from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError


class ApprovalScope(Protocol):
    @property
    def origin(self) -> Literal["API", "LEGACY", "FROZEN"]: ...

    async def record_decision(
        self,
        *,
        approval_id: UUID,
        logical_action_id: str,
        tool_identity: str,
        decision: str,
    ) -> None: ...


class ApprovalEvidencePort(Protocol):
    async def resolve(
        self, session: AsyncSession, *, workspace_id: UUID, run_id: UUID, actor_id: UUID
    ) -> ApprovalScope:
        """Validate the original Run actor, independent of the human approver."""
        ...


def require_evidence(port: ApprovalEvidencePort | None) -> ApprovalEvidencePort:
    if port is None:
        raise AgentHubError(
            "APPROVAL_EVIDENCE_UNAVAILABLE", "Approval evidence is not configured.", 503
        )
    return port
