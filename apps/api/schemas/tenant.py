from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from packages.control_plane.enums import WorkspaceRole


class OrganizationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class OrganizationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    org_role: str


class OrganizationMemberCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    role: Literal["OWNER", "ADMIN", "MEMBER"]


class OrganizationMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["OWNER", "ADMIN", "MEMBER"]


class OrganizationMemberResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    email: str
    role: str


class WorkspaceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: UUID
    name: str = Field(min_length=1, max_length=200)


class WorkspaceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    organization_id: UUID
    name: str
    # Caller-relative access, filled by endpoints that resolve it (the single
    # workspace read). List responses skip the per-workspace access
    # computation and leave these unset; the client fetches the active
    # workspace to learn its own role and permissions.
    org_role: str | None = None
    workspace_role: str | None = None
    permissions: list[str] = []


class WorkspaceMemberCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    role: WorkspaceRole


class WorkspaceMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: WorkspaceRole


class WorkspaceMemberResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    email: str
    role: str
