from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from packages.approvals.delegation import DelegationLevel
from packages.control_plane.rbac import APPROVE_ACTION, RECONCILE_ACTION
from packages.core.execution_context.models import WorkspaceExecutionContext


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    run_id: UUID
    agent_version_id: UUID
    logical_action_id: str
    tool_revision_id: UUID | None
    tool_identity: str
    canonical_arguments: dict[str, Any]
    canonical_args_hash: str
    decision_status: str
    execution_status: str
    requested_by: UUID
    decided_by: UUID | None
    decision_source: Literal["HUMAN", "DELEGATED"] | None = None
    routing_reason: str | None = None
    decided_at: datetime | None
    claimed_at: datetime | None
    executed_at: datetime | None
    expires_at: datetime | None
    failure_code: str | None
    safe_failure_message: str | None
    safe_result: dict[str, Any] | None
    execution_attempt_count: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def for_reader(cls, approval, context: WorkspaceExecutionContext) -> Self:
        response = cls.model_validate(approval)
        if "agent_run" in context.permissions or APPROVE_ACTION in context.permissions:
            return response
        safe_result = None
        if RECONCILE_ACTION in context.permissions and response.safe_result is not None:
            reconciliation = response.safe_result.get("reconciliation")
            if isinstance(reconciliation, dict):
                fields = (
                    "conclusion",
                    "evidence_kind",
                    "note",
                    "reconciled_at",
                    "reconciled_by",
                    "receipt_sha256",
                    "retrieved_at",
                    "source",
                )
                safe_result = {
                    "reconciliation": {
                        key: reconciliation[key] for key in fields if key in reconciliation
                    }
                }
        return response.model_copy(
            update={
                "canonical_arguments": {},
                "safe_result": safe_result,
                "safe_failure_message": None,
            }
        )


class ApprovalInboxResponse(ApprovalResponse):
    """Round and voting progress for the inbox. Run history keeps its frozen shape."""

    proposal_round: int | None = None
    required_approvals: Literal[1, 2] = 1
    first_approved_at: datetime | None = None


class ApprovalDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval: ApprovalInboxResponse
    run_id: UUID
    run_status: str


class ApprovalListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ApprovalInboxResponse]
    total: int


class ApprovalDenyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


class ApprovalPreferencesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: DelegationLevel
    max_auto_denials: int = Field(ge=0, le=10, strict=True)


class ApprovalPreferencesResponse(ApprovalPreferencesRequest):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    identity_ceiling: DelegationLevel
    effective_level: DelegationLevel


class ApprovalReconcileRequest(BaseModel):
    """Human reconciliation of an UNKNOWN_OUTCOME approval (no re-dispatch)."""

    model_config = ConfigDict(extra="forbid")

    conclusion: Literal["CONFIRMED_SUCCEEDED", "CONFIRMED_NOT_EXECUTED"]
    manual: StrictBool = Field(default=False, description="Record an explicit human declaration.")
    receipt: dict[str, Any] | None = Field(
        default=None, description="Optional material for a human declaration, stored as a digest."
    )
    note: str | None = Field(default=None, max_length=500)


class ApprovalReceiptResponse(BaseModel):
    """Read-only external receipt evidence for an approval (query only)."""

    model_config = ConfigDict(extra="forbid")

    logical_action_id: str
    idempotency_key: str
    found: bool
    external_status: str
    receipt: dict[str, Any] | None
    source: str
    retrieved_at: str
    verified_conclusion: Literal["CONFIRMED_SUCCEEDED", "CONFIRMED_NOT_EXECUTED"] | None


class ApprovalBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_ids: list[UUID] = Field(min_length=1, max_length=50)
    decision: Literal["APPROVED", "DENIED"]
    reason: str | None = Field(default=None, max_length=500)


class ApprovalBatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ApprovalInboxResponse]
    run_id: UUID
    run_status: str
