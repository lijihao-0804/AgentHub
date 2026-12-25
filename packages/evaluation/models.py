"""M7-A versioned evaluation dataset and pricing persistence models."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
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


class EvaluationDatasetVersionStatus(StrEnum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"


class EvaluationDatasetSplit(StrEnum):
    DEV = "DEV"
    HOLDOUT = "HOLDOUT"


class EvaluationDatasetCategory(StrEnum):
    RETRIEVAL = "RETRIEVAL"
    KNOWLEDGE_QA = "KNOWLEDGE_QA"
    TOOL = "TOOL"
    NO_ANSWER = "NO_ANSWER"
    FACT_VERIFICATION = "FACT_VERIFICATION"
    APPROVAL = "APPROVAL"
    MULTI_STEP = "MULTI_STEP"
    FAILURE = "FAILURE"
    INTERACTIVE = "INTERACTIVE"
    PREFIX_REGRESSION = "PREFIX_REGRESSION"


class EvaluationDataset(Base):
    __tablename__ = "evaluation_datasets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_evaluation_datasets_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_datasets_created_by",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_datasets_workspace_id"),
        Index("ix_evaluation_datasets_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationHoldoutAnswerGrant(Base):
    __tablename__ = "evaluation_holdout_answer_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["evaluation_datasets.workspace_id", "evaluation_datasets.id"],
            name="fk_holdout_answer_grant_dataset",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "user_id"],
            ["workspace_memberships.workspace_id", "workspace_memberships.user_id"],
            name="fk_holdout_answer_grant_workspace_member",
            ondelete="CASCADE",
        ),
        Index("ix_holdout_answer_grant_member", "workspace_id", "user_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True)
    dataset_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True)


class EvaluationDatasetVersion(Base):
    __tablename__ = "evaluation_dataset_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["evaluation_datasets.workspace_id", "evaluation_datasets.id"],
            name="fk_evaluation_dataset_versions_dataset_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_dataset_versions_created_by",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_dataset_versions_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "dataset_id",
            "version_number",
            name="uq_evaluation_dataset_versions_number",
        ),
        CheckConstraint(
            "version_number > 0", name="ck_evaluation_dataset_versions_number_positive"
        ),
        CheckConstraint(
            "schema_version > 0", name="ck_evaluation_dataset_versions_schema_positive"
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'PUBLISHED')",
            name="ck_evaluation_dataset_versions_status",
        ),
        Index(
            "ix_evaluation_dataset_versions_dataset_status",
            "workspace_id",
            "dataset_id",
            "status",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=EvaluationDatasetVersionStatus.DRAFT
    )
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvaluationDatasetItem(Base):
    __tablename__ = "evaluation_dataset_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["evaluation_dataset_versions.workspace_id", "evaluation_dataset_versions.id"],
            name="fk_evaluation_dataset_items_version_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "case_key",
            name="uq_evaluation_dataset_items_case_key",
        ),
        UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "ordinal",
            name="uq_evaluation_dataset_items_ordinal",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_dataset_items_workspace_id"),
        CheckConstraint(
            "split IN ('DEV', 'HOLDOUT')",
            name="ck_evaluation_dataset_items_split",
        ),
        CheckConstraint(
            "category IN ('RETRIEVAL', 'KNOWLEDGE_QA', 'TOOL', 'NO_ANSWER', 'APPROVAL', "
            "'MULTI_STEP', 'FAILURE', 'INTERACTIVE', 'PREFIX_REGRESSION', "
            "'FACT_VERIFICATION')",
            name="ck_evaluation_dataset_items_category",
        ),
        CheckConstraint("ordinal >= 0", name="ck_evaluation_dataset_items_ordinal_nonnegative"),
        Index(
            "ix_evaluation_dataset_items_version_split",
            "workspace_id",
            "dataset_version_id",
            "split",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    case_key: Mapped[str] = mapped_column(String(200), nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    input: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expected: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    source_provenance: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)


class PricingSnapshot(Base):
    __tablename__ = "pricing_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_pricing_snapshots_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_pricing_snapshots_created_by",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_pricing_snapshots_workspace_id"),
        Index("ix_pricing_snapshots_workspace_effective", "workspace_id", "effective_at"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    input_price_per_1m: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    output_price_per_1m: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    cached_input_price_per_1m: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_note: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)


class EvaluationExperimentStatus(StrEnum):
    DRAFT = "DRAFT"
    READY = "READY"


class EvaluationExperimentPurpose(StrEnum):
    DEVELOPMENT = "DEVELOPMENT"
    HOLDOUT_VALIDATION = "HOLDOUT_VALIDATION"
    RELEASE_GATE = "RELEASE_GATE"


class EvaluationEvidenceLevel(StrEnum):
    """How strong the evidence behind a score is.

    The level is frozen with the experiment and copied to each run.  It exists so a
    deterministic conformance fixture can never be reported as model accuracy, and so a
    release gate can refuse evidence that is weaker than its policy requires.
    """

    DETERMINISTIC_CONFORMANCE = "DETERMINISTIC_CONFORMANCE"
    CONTROLLED_SIMULATION = "CONTROLLED_SIMULATION"
    REAL_PROVIDER = "REAL_PROVIDER"
    PRODUCTION_SAMPLE = "PRODUCTION_SAMPLE"


EVIDENCE_LEVELS = tuple(level.value for level in EvaluationEvidenceLevel)


class EvaluationExperimentRunStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"


class EvaluationCaseResultStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class EvaluationExperiment(Base):
    __tablename__ = "evaluation_experiments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_evaluation_experiments_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["evaluation_dataset_versions.workspace_id", "evaluation_dataset_versions.id"],
            name="fk_evaluation_experiments_dataset_version_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_experiments_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("split IN ('DEV', 'HOLDOUT')", name="ck_evaluation_experiments_split"),
        CheckConstraint(
            "purpose IN ('DEVELOPMENT', 'HOLDOUT_VALIDATION', 'RELEASE_GATE')",
            name="ck_evaluation_experiments_purpose",
        ),
        CheckConstraint(
            "(purpose = 'DEVELOPMENT' AND split = 'DEV') OR "
            "(purpose IN ('HOLDOUT_VALIDATION', 'RELEASE_GATE') AND split = 'HOLDOUT')",
            name="ck_evaluation_experiments_purpose_split",
        ),
        CheckConstraint(
            "repetitions BETWEEN 1 AND 5", name="ck_evaluation_experiments_repetitions"
        ),
        CheckConstraint("status IN ('DRAFT', 'READY')", name="ck_evaluation_experiments_status"),
        CheckConstraint(
            "evidence_level IN ('DETERMINISTIC_CONFORMANCE', 'CONTROLLED_SIMULATION', "
            "'REAL_PROVIDER', 'PRODUCTION_SAMPLE')",
            name="ck_evaluation_experiments_evidence_level",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_experiments_workspace_id"),
        Index("ix_evaluation_experiments_workspace_created", "workspace_id", "created_at"),
        Index(
            "ix_evaluation_experiments_workspace_dataset",
            "workspace_id",
            "dataset_version_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    dataset_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    repetitions: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=EvaluationExperimentStatus.DRAFT
    )
    evidence_level: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EvaluationEvidenceLevel.DETERMINISTIC_CONFORMANCE,
        server_default=EvaluationEvidenceLevel.DETERMINISTIC_CONFORMANCE,
    )
    build_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluator_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    spec_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    spec_hash: Mapped[str | None] = mapped_column(String(64))
    execution_policy_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    profile_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    environment_profile_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    budget_policy: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    holdout_exposure_index: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    @property
    def legacy_runtime_semantics(self) -> bool:
        return bool((self.evaluator_manifest or {}).get("legacy_runtime_semantics", False))


class EvaluationExperimentVariant(Base):
    __tablename__ = "evaluation_experiment_variants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_id"],
            ["evaluation_experiments.workspace_id", "evaluation_experiments.id"],
            name="fk_evaluation_experiment_variants_experiment_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "agent_version_id"],
            ["agent_versions.workspace_id", "agent_versions.id"],
            name="fk_evaluation_experiment_variants_agent_version_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "pricing_snapshot_id"],
            ["pricing_snapshots.workspace_id", "pricing_snapshots.id"],
            name="fk_evaluation_experiment_variants_pricing_workspace",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "ordinal >= 0 AND ordinal < 5", name="ck_evaluation_experiment_variants_ordinal"
        ),
        UniqueConstraint(
            "workspace_id", "id", name="uq_evaluation_experiment_variants_workspace_id"
        ),
        UniqueConstraint(
            "workspace_id",
            "experiment_id",
            "label",
            name="uq_evaluation_experiment_variants_label",
        ),
        UniqueConstraint(
            "workspace_id",
            "experiment_id",
            "ordinal",
            name="uq_evaluation_experiment_variants_ordinal",
        ),
        Index(
            "ix_evaluation_experiment_variants_experiment_ordinal",
            "workspace_id",
            "experiment_id",
            "ordinal",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    agent_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    resolved_spec_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    pricing_snapshot_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    pricing_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_knowledge_snapshots: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    # The Wiki publications frozen with this variant, resolved from the
    # version's already-frozen wiki_binding at experiment creation and never
    # re-resolved when historical experiment data is read.
    effective_wiki_publications: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    variant_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    variant_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationExperimentRun(Base):
    __tablename__ = "evaluation_experiment_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_id"],
            ["evaluation_experiments.workspace_id", "evaluation_experiments.id"],
            name="fk_evaluation_experiment_runs_experiment_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["evaluation_dataset_versions.workspace_id", "evaluation_dataset_versions.id"],
            name="fk_evaluation_experiment_runs_dataset_version_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_experiment_runs_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCEL_REQUESTED', "
            "'CANCELLED')",
            name="ck_evaluation_experiment_runs_status",
        ),
        CheckConstraint("split IN ('DEV', 'HOLDOUT')", name="ck_evaluation_experiment_runs_split"),
        CheckConstraint(
            "purpose IN ('DEVELOPMENT', 'HOLDOUT_VALIDATION', 'RELEASE_GATE')",
            name="ck_evaluation_experiment_runs_purpose",
        ),
        CheckConstraint(
            "repetitions BETWEEN 1 AND 5", name="ck_evaluation_experiment_runs_repetitions"
        ),
        CheckConstraint(
            "evidence_level IN ('DETERMINISTIC_CONFORMANCE', 'CONTROLLED_SIMULATION', "
            "'REAL_PROVIDER', 'PRODUCTION_SAMPLE')",
            name="ck_evaluation_experiment_runs_evidence_level",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_experiment_runs_workspace_id"),
        UniqueConstraint("workspace_id", "external_request_id", name="uq_eval_external_request"),
        CheckConstraint(
            "(external_request_id IS NULL) = (external_execution IS NULL)",
            name="ck_eval_external_plan_pair",
        ),
        Index(
            "ix_evaluation_experiment_runs_experiment_created",
            "workspace_id",
            "experiment_id",
            "created_at",
        ),
        Index(
            "ix_evaluation_experiment_runs_workspace_status",
            "workspace_id",
            "status",
        ),
        Index(
            "ix_evaluation_experiment_runs_lease",
            "status",
            "lease_expires_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=EvaluationExperimentRunStatus.QUEUED
    )
    git_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    external_request_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    external_execution: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    dataset_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    experiment_spec_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_policy_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    profile_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    environment_profile_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    budget_policy: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    repetitions: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence_level: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EvaluationEvidenceLevel.DETERMINISTIC_CONFORMANCE,
        server_default=EvaluationEvidenceLevel.DETERMINISTIC_CONFORMANCE,
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None] = mapped_column(String(96))
    safe_failure_message: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationRunBlindReview(Base):
    """Store structured votes and aggregates only. Keep source text in the original run."""

    __tablename__ = "evaluation_run_blind_reviews"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_eval_blind_reviews_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["submitter_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_submitter",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewer_a_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_reviewer_a",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewer_b_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_reviewer_b",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["adjudicator_id"],
            ["users.id"],
            name="fk_eval_blind_reviews_adjudicator",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "experiment_run_id", name="uq_eval_blind_reviews_run"),
        CheckConstraint(
            "status IN ('REVIEWING', 'ADJUDICATING', 'COMPLETED')",
            name="ck_eval_blind_reviews_status",
        ),
        CheckConstraint(
            "submitter_id <> reviewer_a_id AND submitter_id <> reviewer_b_id "
            "AND submitter_id <> adjudicator_id AND reviewer_a_id <> reviewer_b_id "
            "AND reviewer_a_id <> adjudicator_id AND reviewer_b_id <> adjudicator_id",
            name="ck_eval_blind_reviews_distinct_people",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    submitter_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    reviewer_a_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    reviewer_b_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    adjudicator_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    nonce: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False, default=uuid4)
    plan_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="REVIEWING")
    reviews: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    adjudication: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvaluationExperimentCaseResult(Base):
    __tablename__ = "evaluation_experiment_case_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_case_results_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "experiment_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_case_results_variant_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "dataset_item_id"],
            ["evaluation_dataset_items.workspace_id", "evaluation_dataset_items.id"],
            name="fk_evaluation_case_results_dataset_item_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "agent_run_id"],
            ["agent_runs.workspace_id", "agent_runs.id"],
            name="fk_evaluation_case_results_agent_run_workspace",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')",
            name="ck_evaluation_case_results_status",
        ),
        CheckConstraint("repetition_index >= 0", name="ck_evaluation_case_results_repetition"),
        UniqueConstraint(
            "workspace_id",
            "experiment_run_id",
            "experiment_variant_id",
            "dataset_item_id",
            "repetition_index",
            name="uq_evaluation_case_results_execution_key",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_case_results_workspace_id"),
        Index(
            "ix_evaluation_case_results_workspace_agent_run",
            "workspace_id",
            "agent_run_id",
            postgresql_where=sql_text("agent_run_id IS NOT NULL"),
        ),
        Index(
            "ix_evaluation_case_results_run_status",
            "workspace_id",
            "experiment_run_id",
            "status",
        ),
        Index(
            "ix_evaluation_case_results_run_order",
            "workspace_id",
            "experiment_run_id",
            "dataset_item_id",
            "experiment_variant_id",
            "repetition_index",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_variant_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_item_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    repetition_index: Mapped[int] = mapped_column(Integer, nullable=False)
    case_execution_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=EvaluationCaseResultStatus.PENDING
    )
    agent_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_generation: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    cost_currency: Mapped[str | None] = mapped_column(String(3))
    failure_code: Mapped[str | None] = mapped_column(String(96))
    observed_agent_status: Mapped[str | None] = mapped_column(String(32))
    observed_agent_failure_code: Mapped[str | None] = mapped_column(String(96))
    safe_failure_message: Mapped[str | None] = mapped_column(Text)
    observation: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationExperimentHoldoutExposure(Base):
    __tablename__ = "evaluation_experiment_holdout_exposures"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["evaluation_dataset_versions.workspace_id", "evaluation_dataset_versions.id"],
            name="fk_evaluation_holdout_exposures_dataset_version_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "experiment_id"],
            ["evaluation_experiments.workspace_id", "evaluation_experiments.id"],
            name="fk_evaluation_holdout_exposures_experiment_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_holdout_exposures_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_holdout_exposures_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint("exposure_index > 0", name="ck_evaluation_holdout_exposures_index"),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_holdout_exposures_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "exposure_index",
            name="uq_evaluation_holdout_exposures_dataset_index",
        ),
        Index(
            "ix_evaluation_holdout_exposures_dataset_created",
            "workspace_id",
            "dataset_version_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    exposure_index: Mapped[int] = mapped_column(Integer, nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationMetricResult(Base):
    __tablename__ = "evaluation_metric_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_metrics_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "experiment_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_metrics_variant_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('AVAILABLE', 'NOT_APPLICABLE', 'NOT_AVAILABLE')",
            name="ck_evaluation_metrics_status",
        ),
        UniqueConstraint(
            "workspace_id",
            "experiment_run_id",
            "experiment_variant_id",
            "dimension",
            "category",
            "metric_name",
            name="uq_evaluation_metrics_identity",
        ),
        Index(
            "ix_evaluation_metrics_run_variant",
            "workspace_id",
            "experiment_run_id",
            "experiment_variant_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_variant_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    dimension: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    metric_name: Mapped[str] = mapped_column(String(96), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    value: Mapped[Decimal | None] = mapped_column(Numeric(28, 12))
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    numerator: Mapped[Decimal | None] = mapped_column(Numeric(28, 12))
    denominator: Mapped[Decimal | None] = mapped_column(Numeric(28, 12))
    reason: Mapped[str | None] = mapped_column(String(160))
    evaluator_version: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationMetricSnapshot(Base):
    __tablename__ = "evaluation_metric_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_metric_snapshots_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_evaluation_metric_snapshots_created_by"
        ),
        UniqueConstraint(
            "workspace_id", "experiment_run_id", name="uq_evaluation_metric_snapshots_run"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_metric_snapshots_workspace_id"),
        Index(
            "ix_evaluation_metric_snapshots_workspace_created",
            "workspace_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    evaluator_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    evaluator_manifest_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    case_result_set_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    metrics_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationExperimentComparison(Base):
    __tablename__ = "evaluation_experiment_comparisons"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_comparisons_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "baseline_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_comparisons_baseline_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "candidate_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_comparisons_candidate_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "metric_snapshot_id"],
            ["evaluation_metric_snapshots.workspace_id", "evaluation_metric_snapshots.id"],
            name="fk_evaluation_comparisons_metric_snapshot_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_comparisons_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('COMPLETE', 'INCOMPLETE', 'NOT_COMPARABLE')",
            name="ck_evaluation_comparisons_status",
        ),
        UniqueConstraint(
            "workspace_id",
            "experiment_run_id",
            "baseline_variant_id",
            "candidate_variant_id",
            name="uq_evaluation_comparisons_pair",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_comparisons_workspace_id"),
        Index(
            "ix_evaluation_comparisons_run",
            "workspace_id",
            "experiment_run_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    baseline_variant_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    candidate_variant_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    metric_snapshot_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    metric_snapshot_hash: Mapped[str | None] = mapped_column(String(64))
    baseline_variant_hash: Mapped[str | None] = mapped_column(String(64))
    candidate_variant_hash: Mapped[str | None] = mapped_column(String(64))
    evaluator_manifest_hash: Mapped[str | None] = mapped_column(String(64))
    comparison_hash: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    evaluator_versions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    metrics: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    missing_pairs: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    paired_pairs: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_by: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationAblationFactor(StrEnum):
    RETRIEVAL = "RETRIEVAL"
    PROMPT = "PROMPT"
    MODEL = "MODEL"
    MULTI_FACTOR_CHANGE = "MULTI_FACTOR_CHANGE"
    NO_CHANGE = "NO_CHANGE"


class EvaluationAblationResult(Base):
    __tablename__ = "evaluation_ablation_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "comparison_id"],
            [
                "evaluation_experiment_comparisons.workspace_id",
                "evaluation_experiment_comparisons.id",
            ],
            name="fk_evaluation_ablation_comparison_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "experiment_run_id"],
            ["evaluation_experiment_runs.workspace_id", "evaluation_experiment_runs.id"],
            name="fk_evaluation_ablation_run_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "baseline_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_ablation_baseline_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "candidate_variant_id"],
            ["evaluation_experiment_variants.workspace_id", "evaluation_experiment_variants.id"],
            name="fk_evaluation_ablation_candidate_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_ablation_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "factor IN ('RETRIEVAL', 'PROMPT', 'MODEL', 'MULTI_FACTOR_CHANGE', 'NO_CHANGE')",
            name="ck_evaluation_ablation_factor",
        ),
        UniqueConstraint("workspace_id", "comparison_id", name="uq_evaluation_ablation_comparison"),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_ablation_workspace_id"),
        Index("ix_evaluation_ablation_run", "workspace_id", "experiment_run_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    comparison_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    baseline_variant_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    candidate_variant_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    factor: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_paths: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    baseline_factor_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    candidate_factor_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    analysis_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationReleaseGateDecisionStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class EvaluationReleaseGatePolicy(Base):
    __tablename__ = "evaluation_release_gate_policies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_evaluation_gate_policies_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_gate_policies_created_by",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_gate_policies_workspace_id"),
        UniqueConstraint("workspace_id", "name", name="uq_evaluation_gate_policies_name"),
        Index("ix_evaluation_gate_policies_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    policy_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationReleaseGateDecision(Base):
    __tablename__ = "evaluation_release_gate_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "comparison_id"],
            [
                "evaluation_experiment_comparisons.workspace_id",
                "evaluation_experiment_comparisons.id",
            ],
            name="fk_evaluation_gate_decisions_comparison_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            [
                "evaluation_release_gate_policies.workspace_id",
                "evaluation_release_gate_policies.id",
            ],
            name="fk_evaluation_gate_decisions_policy_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_evaluation_gate_decisions_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('PASS', 'FAIL', 'INCONCLUSIVE')", name="ck_evaluation_gate_decisions_status"
        ),
        Index(
            "uq_eval_gate_decisions_nonv3_method",
            "workspace_id",
            "comparison_id",
            "policy_id",
            "method_version",
            unique=True,
            postgresql_where=sql_text(
                "method_version IS NOT NULL AND method_version <> 'release_gate_v3'"
            ),
        ),
        Index(
            "uq_eval_gate_decisions_v3_hash",
            "workspace_id",
            "comparison_id",
            "policy_id",
            "decision_hash",
            unique=True,
            postgresql_where=sql_text("method_version = 'release_gate_v3'"),
        ),
        UniqueConstraint("workspace_id", "id", name="uq_evaluation_gate_decisions_workspace_id"),
        Index("ix_evaluation_gate_decisions_comparison", "workspace_id", "comparison_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    comparison_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    rule_results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    reasons: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    comparison_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Release-gate method version. NULL = historical decision computed with the legacy
    # evaluator semantics; explicit versions prevent silent semantic drift on old rows.
    method_version: Mapped[str | None] = mapped_column(String(48))
    # V2-5 version governance: link a decision to the scoring revision and evidence assessment.
    supersedes_decision_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    evidence_assessment_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    evidence_assessment_hash: Mapped[str | None] = mapped_column(String(64))
    scoring_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


_INTERACTIVE_EXECUTION_STATUS_SQL = (
    "execution_status IN ('PREPARING', 'RUNNING', 'COMPLETED', 'RECOVERY_REQUIRED', 'TERMINATED')"
)
_INTERACTIVE_CLEANUP_STATUS_SQL = (
    "cleanup_status IN ('PENDING', 'TEARDOWN_COMPLETE', 'TEARDOWN_FAILED', 'CLEANUP_BLOCKED')"
)
_INTERACTIVE_DISPATCH_STATUS_SQL = (
    "dispatch_status IN ('RESERVED', 'BOUND', 'DISPATCH_INTENT', "
    "'TERMINAL', 'UNKNOWN_OUTCOME', 'RECOVERY_REQUIRED')"
)


class InteractiveEpisode(Base):
    """Durable execution and cleanup evidence for one interactive case."""

    __tablename__ = "evaluation_interactive_episodes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "case_id"],
            [
                "evaluation_experiment_case_results.workspace_id",
                "evaluation_experiment_case_results.id",
            ],
            name="fk_interactive_episodes_case_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "thread_id"],
            ["agent_threads.workspace_id", "agent_threads.id"],
            name="fk_interactive_episodes_thread_workspace",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "workspace_id",
            "case_id",
            name="uq_interactive_episodes_workspace_case",
        ),
        UniqueConstraint(
            "workspace_id",
            "instance_id",
            name="uq_interactive_episodes_workspace_instance",
        ),
        UniqueConstraint(
            "workspace_id",
            "reserved_thread_id",
            name="uq_interactive_episodes_workspace_reserved_thread",
        ),
        UniqueConstraint(
            "workspace_id",
            "thread_id",
            name="uq_interactive_episodes_workspace_thread",
        ),
        UniqueConstraint(
            "workspace_id",
            "customer_id",
            name="uq_interactive_episodes_workspace_customer_id",
        ),
        UniqueConstraint(
            "workspace_id",
            "customer_ref",
            name="uq_interactive_episodes_workspace_customer_ref",
        ),
        CheckConstraint(
            "fixture_ref IN ('support_customer', 'ops_service', 'analytics_warehouse', "
            "'refund_synthetic', 'education_synthetic', 'research_synthetic')",
            name="ck_interactive_episodes_fixture_ref",
        ),
        CheckConstraint("seed >= 0", name="ck_interactive_episodes_seed"),
        CheckConstraint(
            "thread_id IS NULL OR thread_id = reserved_thread_id",
            name="ck_interactive_episodes_reserved_thread",
        ),
        CheckConstraint(
            "instance_id = case_id",
            name="ck_interactive_episodes_instance_case",
        ),
        CheckConstraint(
            "(fixture_ref = 'support_customer' AND env_kind = 'support_fixture' AND "
            "env_version = 'environment-v2') OR (fixture_ref = 'ops_service' AND env_kind ="
            " 'ops_fixture' AND env_version IN ('sandbox-v1', 'sandbox-v2')) OR (fixture_ref = "
            "'analytics_warehouse' AND env_kind = 'analytics_fixture' AND env_version IN "
            "('sandbox-v1', 'sandbox-v2')) OR (fixture_ref IN ('refund_synthetic', "
            "'education_synthetic', 'research_synthetic') AND "
            "env_kind = 'business_fixture' AND env_version = 'transaction-v1')",
            name="ck_interactive_episodes_environment_kind",
        ),
        CheckConstraint(
            "simulator_version IN ('scripted-disclosure-v1', 'dynamic-persona-v1') AND "
            "driver_version = 'interactive-driver-v2'",
            name="ck_interactive_episodes_protocol_versions",
        ),
        CheckConstraint(
            _INTERACTIVE_EXECUTION_STATUS_SQL,
            name="ck_interactive_episodes_execution_status",
        ),
        CheckConstraint(
            _INTERACTIVE_CLEANUP_STATUS_SQL,
            name="ck_interactive_episodes_cleanup_status",
        ),
        CheckConstraint(
            "cleanup_attempts >= 0",
            name="ck_interactive_episodes_cleanup_attempts",
        ),
        CheckConstraint(
            "input_hash ~ '^[0-9a-f]{64}$' AND "
            "policy_hash ~ '^[0-9a-f]{64}$' AND "
            "fixture_hash ~ '^[0-9a-f]{64}$'",
            name="ck_interactive_episodes_hash_formats",
        ),
        CheckConstraint(
            "(customer_id IS NULL AND customer_ref IS NULL AND (fixture_created_at IS NULL "
            "OR fixture_ref <> 'support_customer')) OR (fixture_ref = 'support_customer' "
            "AND customer_id IS NOT NULL AND customer_ref IS NOT NULL AND "
            "fixture_created_at IS NOT NULL)",
            name="ck_interactive_episodes_customer_binding",
        ),
        CheckConstraint(
            "(assertion IS NULL AND assertion_hash IS NULL AND "
            "assertion_source IS NULL AND assertion_recorded_at IS NULL) OR "
            "(assertion IS NOT NULL AND assertion_hash IS NOT NULL AND "
            "assertion_source IS NOT NULL AND assertion_recorded_at IS NOT NULL)",
            name="ck_interactive_episodes_assertion_binding",
        ),
        CheckConstraint(
            "(observation_envelope IS NULL AND observation_hash IS NULL AND "
            "observation_recorded_at IS NULL) OR "
            "(observation_envelope IS NOT NULL AND observation_hash IS NOT NULL AND "
            "observation_recorded_at IS NOT NULL)",
            name="ck_interactive_episodes_observation_binding",
        ),
        CheckConstraint(
            "assertion_hash IS NULL OR assertion_hash ~ '^[0-9a-f]{64}$'",
            name="ck_interactive_episodes_assertion_hash",
        ),
        CheckConstraint(
            "observation_hash IS NULL OR observation_hash ~ '^[0-9a-f]{64}$'",
            name="ck_interactive_episodes_observation_hash",
        ),
        Index(
            "ix_interactive_episodes_cleanup_retry",
            "cleanup_status",
            "cleanup_next_attempt_at",
            "workspace_id",
            "case_id",
        ),
        Index(
            "ix_interactive_episodes_execution_status",
            "workspace_id",
            "execution_status",
        ),
    )

    case_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    instance_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    reserved_thread_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    thread_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    seed: Mapped[int] = mapped_column(Integer, nullable=False)
    fixture_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    fixture_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    env_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    env_version: Mapped[str] = mapped_column(String(64), nullable=False)
    simulator_version: Mapped[str] = mapped_column(String(64), nullable=False)
    driver_version: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    customer_ref: Mapped[str | None] = mapped_column(String(128))
    fixture_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prepare_stage: Mapped[str] = mapped_column(String(32), nullable=False)
    execution_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="PREPARING"
    )
    termination_reason: Mapped[str | None] = mapped_column(String(96))
    assertion: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    assertion_hash: Mapped[str | None] = mapped_column(String(64))
    assertion_source: Mapped[str | None] = mapped_column(String(128))
    assertion_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation_envelope: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    observation_hash: Mapped[str | None] = mapped_column(String(64))
    observation_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="PENDING"
    )
    cleanup_error: Mapped[str | None] = mapped_column(String(96))
    cleanup_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    cleanup_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class InteractiveEpisodeTurn(Base):
    """One fenced turn and its exact ThreadTurn/AgentRun binding."""

    __tablename__ = "evaluation_interactive_episode_turns"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "case_id"],
            [
                "evaluation_interactive_episodes.workspace_id",
                "evaluation_interactive_episodes.case_id",
            ],
            name="fk_interactive_episode_turns_episode_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "thread_turn_id"],
            ["thread_turns.workspace_id", "thread_turns.id"],
            name="fk_interactive_episode_turns_thread_turn_workspace",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "agent_run_id"],
            ["agent_runs.workspace_id", "agent_runs.id"],
            name="fk_interactive_episode_turns_agent_run_workspace",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "workspace_id",
            "case_id",
            "turn_index",
            name="uq_interactive_episode_turns_case_index",
        ),
        UniqueConstraint(
            "workspace_id",
            "case_id",
            "client_token",
            name="uq_interactive_episode_turns_case_token",
        ),
        UniqueConstraint(
            "workspace_id",
            "thread_turn_id",
            name="uq_interactive_episode_turns_workspace_thread_turn",
        ),
        UniqueConstraint(
            "workspace_id",
            "agent_run_id",
            name="uq_interactive_episode_turns_workspace_agent_run",
        ),
        CheckConstraint(
            "turn_index >= 0",
            name="ck_interactive_episode_turns_index",
        ),
        CheckConstraint(
            _INTERACTIVE_DISPATCH_STATUS_SQL,
            name="ck_interactive_episode_turns_dispatch_status",
        ),
        CheckConstraint(
            "input_hash ~ '^[0-9a-f]{64}$'",
            name="ck_interactive_episode_turns_input_hash",
        ),
        CheckConstraint(
            "evidence_hash IS NULL OR evidence_hash ~ '^[0-9a-f]{64}$'",
            name="ck_interactive_episode_turns_evidence_hash",
        ),
        CheckConstraint(
            "(thread_turn_id IS NULL AND agent_run_id IS NULL) OR "
            "(thread_turn_id IS NOT NULL AND agent_run_id IS NOT NULL)",
            name="ck_interactive_episode_turns_binding_pair",
        ),
        CheckConstraint(
            "(evidence IS NULL AND evidence_hash IS NULL) OR "
            "(evidence IS NOT NULL AND evidence_hash IS NOT NULL)",
            name="ck_interactive_episode_turns_evidence_binding",
        ),
        CheckConstraint(
            "dispatch_status NOT IN "
            "('DISPATCH_INTENT', 'TERMINAL', 'UNKNOWN_OUTCOME', "
            "'RECOVERY_REQUIRED') OR "
            "(thread_turn_id IS NOT NULL AND agent_run_id IS NOT NULL AND "
            "dispatch_intent_at IS NOT NULL)",
            name="ck_interactive_episode_turns_dispatch_binding",
        ),
        Index(
            "ix_interactive_episode_turns_case_index",
            "workspace_id",
            "case_id",
            "turn_index",
        ),
        Index(
            "ix_interactive_episode_turns_agent_run",
            "workspace_id",
            "agent_run_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    case_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    client_token: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_turn_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    agent_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    dispatch_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="RESERVED"
    )
    dispatch_intent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    terminal_status: Mapped[str | None] = mapped_column(String(32))
    failure_code: Mapped[str | None] = mapped_column(String(96))
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    evidence_hash: Mapped[str | None] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


__all__ = [
    "EvaluationDataset",
    "EvaluationDatasetCategory",
    "EvaluationDatasetItem",
    "EvaluationDatasetSplit",
    "EvaluationDatasetVersion",
    "EvaluationDatasetVersionStatus",
    "EvaluationExperiment",
    "EvaluationCaseResultStatus",
    "EvaluationExperimentCaseResult",
    "EvaluationExperimentHoldoutExposure",
    "EvaluationExperimentPurpose",
    "EvaluationExperimentRun",
    "EvaluationRunBlindReview",
    "EvaluationExperimentRunStatus",
    "EvaluationExperimentStatus",
    "EvaluationExperimentVariant",
    "EvaluationMetricResult",
    "EvaluationMetricSnapshot",
    "EvaluationExperimentComparison",
    "EvaluationAblationFactor",
    "EvaluationAblationResult",
    "EvaluationReleaseGateDecisionStatus",
    "EvaluationReleaseGatePolicy",
    "EvaluationReleaseGateDecision",
    "InteractiveEpisode",
    "InteractiveEpisodeTurn",
    "PricingSnapshot",
]

# Import after the evaluation tables above are declared.  The case budget
# module references those tables by name and remains metadata-registered even
# though its persistence contract is exposed to the Run ledger.
from packages.evaluation import case_budget_models as _case_budget_models  # noqa: E402,F401
