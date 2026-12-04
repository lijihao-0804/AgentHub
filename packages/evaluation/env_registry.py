"""Versioned evaluation environment registry (V2-6c, D09). Reuses TaskEnvironment concepts."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class EvaluationEnvironmentProfile(Base):
    __tablename__ = "evaluation_environment_profiles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_env_profiles_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('DRAFT','PUBLISHED')", name="ck_eval_env_profiles_status"),
        UniqueConstraint(
            "workspace_id", "name", "version", name="uq_eval_env_profiles_name_version"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_env_profiles_workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    capability_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    resource_scope: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EnvironmentRegistryService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(
        self,
        *,
        workspace_id: UUID,
        created_by: UUID,
        name: str,
        kind: str,
        version: str,
        capability_manifest: dict[str, Any] | None = None,
        resource_scope: dict[str, Any] | None = None,
    ) -> EvaluationEnvironmentProfile:
        profile = EvaluationEnvironmentProfile(
            workspace_id=workspace_id,
            name=name,
            kind=kind,
            version=version,
            capability_manifest=capability_manifest or {},
            resource_scope=resource_scope or {},
            created_by=created_by,
        )
        self._session.add(profile)
        await self._session.flush()
        return profile

    async def publish(
        self, *, workspace_id: UUID, profile_id: UUID
    ) -> EvaluationEnvironmentProfile:
        from sqlalchemy import select

        from packages.core.errors.exceptions import AgentHubError

        profile = await self._session.scalar(
            select(EvaluationEnvironmentProfile).where(
                EvaluationEnvironmentProfile.workspace_id == workspace_id,
                EvaluationEnvironmentProfile.id == profile_id,
            )
        )
        if profile is None:
            raise AgentHubError(
                "EVALUATION_ENV_PROFILE_NOT_FOUND", "The environment profile was not found.", 404
            )
        profile.status = "PUBLISHED"
        await self._session.flush()
        return profile
