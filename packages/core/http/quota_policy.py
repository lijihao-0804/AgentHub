"""Operator-only workspace limits and exact, whole-dispatch price attestations."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Count = Annotated[int, Field(strict=True, gt=0, lt=2**52)]


class ProfileBound(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    profile_id: UUID
    credential_id: UUID
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    max_tokens: Count
    max_context_tokens: Count
    temperature: Decimal = Field(ge=0, allow_inf_nan=False)
    timeout_seconds: Decimal = Field(gt=0, allow_inf_nan=False)
    operation: Literal["generate", "stream"]
    request_mode: Literal["provider_default", "non_thinking", "selector_non_thinking"] = (
        "provider_default"
    )
    tokens: Count
    cost_micros: Count
    basis_identity: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def check_bound(self):
        if self.tokens < max(self.max_context_tokens, self.max_tokens):
            raise ValueError("Attested tokens must cover the full profile window")
        if self.basis_identity.strip() != self.basis_identity or "\x00" in self.basis_identity:
            raise ValueError("Invalid price evidence")
        return self


class WorkspaceQuotaPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    organization_id: UUID
    workspace_id: UUID
    guarded: bool = Field(default=False, strict=True)
    run_inflight: Count
    run_rpm: Count
    model_inflight: Count
    model_rpm: Count
    model_tpm: Count
    # AgentHub principal within this workspace, never an external Coach subject.
    model_user_rpm: Count | None = None
    model_user_daily_micros: Count | None = None
    daily_micros: Count
    monthly_micros: Count
    currency: str = Field(pattern="^[A-Z]{3}$")
    bounds: tuple[ProfileBound, ...]

    @model_validator(mode="after")
    def check_policy(self):
        if not self.workspace_id.int or not self.organization_id.int:
            raise ValueError("Missing tenant identity")
        keys = {(b.profile_id, b.operation, b.request_mode) for b in self.bounds}
        if len(keys) != len(self.bounds):
            raise ValueError("Ambiguous profile bound")
        return self
