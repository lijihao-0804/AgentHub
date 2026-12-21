"""Read-only release checks performed inside the caller's activation transaction."""

from dataclasses import asdict, dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import WorkspaceExecutionContext


@dataclass(frozen=True, slots=True)
class ReleaseVariant:
    agent_version_id: UUID
    resolved_spec_hash: str
    knowledge_hash: str


@dataclass(frozen=True, slots=True)
class ReleaseEvidence:
    workspace_id: UUID
    policy_id: UUID
    run_id: UUID
    comparison_id: UUID
    decision_id: UUID
    baseline: ReleaseVariant
    candidate: ReleaseVariant
    assessment_hash: str
    facts_hash: str

    def binding_hash(self) -> str:
        fields = asdict(self)
        for key in ("workspace_id", "policy_id", "run_id", "comparison_id", "decision_id"):
            fields[key] = str(fields[key])
        for key in ("baseline", "candidate"):
            fields[key]["agent_version_id"] = str(fields[key]["agent_version_id"])
        return canonical_json_hash(fields)


@dataclass(frozen=True, slots=True)
class QualifiedRelease:
    evidence: ReleaseEvidence
    binding_hash: str


class ReleaseQualificationPort(Protocol):
    async def require_policy(
        self, session: AsyncSession, context: WorkspaceExecutionContext, policy_id: UUID
    ) -> None: ...

    async def qualify(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        policy_id: UUID,
        run_id: UUID,
        comparison_id: UUID,
        decision_id: UUID,
    ) -> QualifiedRelease: ...
