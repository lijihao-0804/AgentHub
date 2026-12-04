"""Evaluation execution-policy models (V2-1a, D01).

Additive tables only. These are the persistence layer for the shared dispatch PEP; the
guard/resolver (V2-1c) and call-site enforcement (V2-1d/e) build on them. Published policy
versions are immutable; revocation is an append-only record.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class EvaluationExecutionMode(StrEnum):
    READ_ONLY = "READ_ONLY"
    SANDBOX = "SANDBOX"
    MOCK = "MOCK"
    REPLAY = "REPLAY"
    LIVE = "LIVE"


class EvaluationDispatchOutcome(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    MOCK = "MOCK"
    REPLAY = "REPLAY"


class EvaluationExecutionPolicyStatus(StrEnum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"


class EvaluationExecutionPolicy(Base):
    __tablename__ = "evaluation_execution_policies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_exec_policies_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_exec_policies_workspace_id"),
        UniqueConstraint("workspace_id", "name", name="uq_eval_exec_policies_name"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationExecutionPolicyVersion(Base):
    __tablename__ = "evaluation_execution_policy_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["evaluation_execution_policies.workspace_id", "evaluation_execution_policies.id"],
            name="fk_eval_exec_policy_versions_policy",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "mode IN ('READ_ONLY','SANDBOX','MOCK','REPLAY','LIVE')",
            name="ck_eval_exec_policy_versions_mode",
        ),
        CheckConstraint(
            "status IN ('DRAFT','PUBLISHED')",
            name="ck_eval_exec_policy_versions_status",
        ),
        UniqueConstraint(
            "workspace_id", "policy_id", "revision", name="uq_eval_exec_policy_versions_rev"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_exec_policy_versions_workspace_id"),
        Index("ix_eval_exec_policy_versions_policy", "workspace_id", "policy_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    mode: Mapped[str] = mapped_column(String(24), nullable=False, default="READ_ONLY")
    tool_rules: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    allowed_resource_scopes: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    allowed_connection_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    effect_allowlist: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    network_policy_ref: Mapped[str | None] = mapped_column(String(200))
    environment_profile_ref: Mapped[str | None] = mapped_column(String(200))
    limits: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvaluationExecutionPolicyRevocation(Base):
    __tablename__ = "evaluation_execution_policy_revocations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "policy_version_id"],
            [
                "evaluation_execution_policy_versions.workspace_id",
                "evaluation_execution_policy_versions.id",
            ],
            name="fk_eval_exec_policy_revocations_version",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id", "policy_version_id", name="uq_eval_exec_policy_revocations_version"
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    revoked_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationRunBinding(Base):
    __tablename__ = "evaluation_run_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "policy_version_id"],
            [
                "evaluation_execution_policy_versions.workspace_id",
                "evaluation_execution_policy_versions.id",
            ],
            name="fk_eval_run_bindings_policy_version",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "agent_run_id", name="uq_eval_run_bindings_agent_run"),
        UniqueConstraint("workspace_id", "id", name="uq_eval_run_bindings_workspace_id"),
        Index("ix_eval_run_bindings_experiment_run", "workspace_id", "experiment_run_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    case_result_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    agent_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    environment_instance_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    lease_fence: Mapped[int | None] = mapped_column(BigInteger)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="EVALUATION")
    principal_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationDispatchDecision(Base):
    __tablename__ = "evaluation_dispatch_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "run_binding_id"],
            ["evaluation_run_bindings.workspace_id", "evaluation_run_bindings.id"],
            name="fk_eval_dispatch_decisions_binding",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "decision IN ('ALLOW','DENY','MOCK','REPLAY')",
            name="ck_eval_dispatch_decisions_decision",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_dispatch_decisions_workspace_id"),
        Index("ix_eval_dispatch_decisions_binding", "workspace_id", "run_binding_id"),
        Index("ix_eval_dispatch_decisions_action", "workspace_id", "logical_action_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    run_binding_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    effect: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    destination_scope_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tool_revision_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    args_hash: Mapped[str | None] = mapped_column(String(64))
    logical_action_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    lease_fence: Mapped[int | None] = mapped_column(BigInteger)
    decision_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationDispatchPermit(Base):
    """Single-use dispatch permit (V2-1g). Consumed atomically before a handler runs."""

    __tablename__ = "evaluation_dispatch_permits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "run_binding_id"],
            ["evaluation_run_bindings.workspace_id", "evaluation_run_bindings.id"],
            name="fk_eval_dispatch_permits_binding",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["evaluation_dispatch_decisions.workspace_id", "evaluation_dispatch_decisions.id"],
            name="fk_eval_dispatch_permits_decision",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_dispatch_permits_workspace_id"),
        UniqueConstraint("workspace_id", "permit_hash", name="uq_eval_dispatch_permits_hash"),
        Index("ix_eval_dispatch_permits_binding", "workspace_id", "run_binding_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    run_binding_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    permit_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_fence: Mapped[int | None] = mapped_column(BigInteger)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
