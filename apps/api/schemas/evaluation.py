from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class EvaluationDatasetCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4_000)


class EvaluationDatasetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    description: str | None
    created_by: UUID
    created_at: datetime


class EvaluationDatasetItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_key: str = Field(min_length=1, max_length=200)
    split: str
    category: str
    input: dict[str, Any]
    expected: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    source_provenance: dict[str, Any]
    ordinal: int = Field(ge=0)


class EvaluationDatasetItemResponse(EvaluationDatasetItemRequest):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    dataset_version_id: UUID


class EvaluationDatasetVersionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1)
    items: list[EvaluationDatasetItemRequest] = Field(min_length=1)


class EvaluationDatasetVersionFromRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    base_version_id: UUID
    case_key: str = Field(min_length=1, max_length=200)
    split: str = "DEV"
    category: str
    expected: dict[str, Any]
    tags: list[str] = Field(default_factory=list)
    cutoff_step_index: int | None = Field(default=None, ge=0)
    available_actions: list[str] | None = None


class EvaluationDatasetVersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    dataset_id: UUID
    version_number: int
    schema_version: int
    content_hash: str = Field(min_length=64, max_length=64)
    status: str
    created_by: UUID
    created_at: datetime
    published_at: datetime | None
    item_count: int | None = Field(default=None, ge=0)


class EvaluationDatasetVersionDetailResponse(EvaluationDatasetVersionResponse):
    items: list[EvaluationDatasetItemResponse]


class PricingSnapshotCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    currency: str = Field(min_length=3, max_length=3)
    input_price_per_1m: Decimal = Field(ge=0)
    output_price_per_1m: Decimal = Field(ge=0)
    cached_input_price_per_1m: Decimal | None = Field(default=None, ge=0)
    effective_at: datetime
    source_note: str = Field(min_length=1, max_length=4_000)


class PricingSnapshotResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    provider: str
    model: str
    currency: str
    input_price_per_1m: Decimal
    output_price_per_1m: Decimal
    cached_input_price_per_1m: Decimal | None
    effective_at: datetime
    source_note: str
    content_hash: str = Field(min_length=64, max_length=64)
    created_at: datetime
    created_by: UUID


class EvaluationExperimentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4_000)
    dataset_version_id: UUID
    split: str
    purpose: str
    repetitions: int = Field(default=1, ge=1, le=5)
    # The evidence this experiment is allowed to claim.  A deterministic conformance
    # fixture must not be reported as model accuracy, so the level is frozen with the
    # experiment and copied to every run.
    evidence_level: str = "DETERMINISTIC_CONFORMANCE"
    # Opting an experiment into LLM-as-judge scoring.  The profile is frozen at
    # creation time into the evaluator manifest, so changing it afterwards is
    # impossible by construction -- a different judge is a different experiment.
    judge_model_profile_id: UUID | None = None
    judge_rubric: (
        Literal[
            "answer-quality",
            "answer-quality-veto",
            "action-history-veto",
            "required-facts-veto",
            "claim-verification-veto",
        ]
        | None
    ) = None
    # A multi-judge experiment: two to four frozen profiles plus an aggregation
    # strategy.  Mutually exclusive with the single-profile field above.
    judge_model_profile_ids: list[UUID] | None = Field(default=None, min_length=2, max_length=4)
    judge_strategy: str = "MAJORITY"
    judge_pricing_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=4)
    interactive_version: str = "v2"
    interactive_slot_profile_id: UUID | None = None
    interactive_slot_pricing_id: UUID | None = None
    interactive_simulator_profile_id: UUID | None = None
    interactive_simulator_pricing_id: UUID | None = None
    interactive_simulator_seed: int | None = Field(default=None, strict=True, ge=0, lt=2**31)
    interactive_simulator_max_turns: int | None = Field(default=None, strict=True, ge=2, le=10)
    execution_policy_version_id: UUID | None = None
    profile_version_id: UUID | None = None
    environment_profile_version_id: UUID | None = None
    budget_policy: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_judge(self):
        members = self.judge_model_profile_ids or []
        if self.judge_rubric is not None and self.judge_model_profile_id is None and not members:
            raise ValueError("Select a judge model before choosing a rubric.")
        if self.judge_rubric == "required-facts-veto" and members:
            raise ValueError("Required facts need a single judge profile.")
        if self.judge_rubric == "claim-verification-veto" and members:
            raise ValueError("Claim verification needs a single judge profile.")
        if len(set(members)) != len(members):
            raise ValueError("Judge ensemble members must be distinct model profiles.")
        return self

    @model_validator(mode="after")
    def validate_simulator(self):
        options = (
            self.interactive_simulator_profile_id,
            self.interactive_simulator_pricing_id,
            self.interactive_simulator_seed,
            self.interactive_simulator_max_turns,
        )
        if any(v is not None for v in options) and (
            None in options or self.purpose != "DEVELOPMENT" or self.split != "DEV"
        ):
            raise ValueError("Provide all simulator fields for a DEVELOPMENT experiment on DEV.")
        return self


class EvaluationExperimentVariantCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=128)
    agent_version_id: UUID
    pricing_snapshot_id: UUID
    ordinal: int = Field(ge=0, lt=5)
    variant_metadata: dict[str, Any] = Field(default_factory=dict)


class EvaluationExperimentVariantResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    experiment_id: UUID
    label: str
    agent_version_id: UUID
    # The agent this version belongs to, filled by the route from the
    # AgentVersion table; None only if the version row vanished.
    agent_id: UUID | None = None
    resolved_spec_hash: str = Field(min_length=64, max_length=64)
    pricing_snapshot_id: UUID
    pricing_snapshot_hash: str = Field(min_length=64, max_length=64)
    effective_knowledge_snapshots: list[dict[str, str]]
    variant_metadata: dict[str, Any]
    variant_hash: str = Field(min_length=64, max_length=64)
    ordinal: int
    created_at: datetime


class EvaluationExperimentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    description: str | None
    dataset_id: UUID
    dataset_version_id: UUID
    dataset_content_hash: str = Field(min_length=64, max_length=64)
    dataset_schema_version: int
    split: str
    purpose: str
    repetitions: int
    evidence_level: str
    status: str
    build_sha: str = Field(min_length=7, max_length=64)
    evaluator_manifest: dict[str, Any]
    execution_policy_version_id: UUID | None = None
    profile_version_id: UUID | None = None
    environment_profile_version_id: UUID | None = None
    budget_policy: dict[str, Any] = Field(default_factory=dict)
    legacy_runtime_semantics: bool = False
    spec_json: dict[str, Any] | None
    spec_hash: str | None = Field(default=None, min_length=64, max_length=64)
    holdout_exposure_index: int | None = None
    holdout_exposure_count: int | None = Field(default=None, ge=0)
    created_by: UUID
    created_at: datetime


class EvaluationHoldoutBudgetResponse(BaseModel):
    max_exposures: int
    used_exposures: int
    remaining_exposures: int


class EvaluationExperimentDetailResponse(EvaluationExperimentResponse):
    variants: list[EvaluationExperimentVariantResponse]
    shared_holdout_budget: EvaluationHoldoutBudgetResponse | None = None


class EvaluationExperimentRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    closed_report: dict[str, Any] | None = None
    external_execution: dict[str, Any] | None = None
    id: UUID
    workspace_id: UUID
    experiment_id: UUID
    status: str
    git_commit: str = Field(min_length=7, max_length=64)
    dataset_version_id: UUID
    dataset_hash: str = Field(min_length=64, max_length=64)
    experiment_spec_hash: str = Field(min_length=64, max_length=64)
    split: str
    purpose: str
    repetitions: int
    evidence_level: str
    started_at: datetime | None
    completed_at: datetime | None
    failure_code: str | None
    safe_failure_message: str | None
    # The exposure index is not a column on the run: it lives in the holdout exposure
    # ledger and is supplied by the route with model_copy.  Without a default, building
    # the response from the ORM row raises before that update ever happens, so every
    # attempt to start or read an experiment run answers 500.
    holdout_exposure_index: int | None = None
    created_by: UUID
    created_at: datetime


class EvaluationExperimentRunProgressResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int
    pending: int
    running: int
    completed: int
    failed: int
    cancelled: int
    progress: float


class EvaluationEvidenceTaskSuccessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    value: float | None
    reason: str | None


class EvaluationRedactedObservationResponse(BaseModel):
    """Empty compatibility envelope; list clients never receive stored observations."""

    model_config = ConfigDict(extra="forbid")


class EvaluationCaseResultResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    experiment_run_id: UUID
    experiment_variant_id: UUID
    dataset_item_id: UUID
    repetition_index: int
    case_execution_key: str
    status: str
    case_key: str | None = None
    category: str | None = None
    variant_label: str | None = None
    task_success: EvaluationEvidenceTaskSuccessResponse | None = None
    agent_run_id: UUID | None
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_tokens: int | None
    cost_amount: Decimal | None
    cost_currency: str | None
    failure_code: str | None
    observed_agent_status: str | None
    observed_agent_failure_code: str | None
    safe_failure_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

    @computed_field(description="Deprecated compatibility field, always empty. Use safe evidence.")
    @property
    def observation(self) -> EvaluationRedactedObservationResponse:
        # Never read the ORM observation, including for managers. Safe summary
        # and evidence fields are projected explicitly by the evidence service.
        return EvaluationRedactedObservationResponse()


class EvaluationCaseResultListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int
    items: list[EvaluationCaseResultResponse]


class EvaluationEvidenceTurnResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_index: int
    agent_run_id: str | None
    status: str | None


class EvaluationEvidenceEpisodeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: str
    execution_status: str
    cleanup_status: str
    cleanup_error: str | None
    termination_reason: str | None
    thread_id: str | None
    observation_hash: str | None
    assertion_hash: str | None
    turns: list[EvaluationEvidenceTurnResponse]


class EvaluationEvidenceStepResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_order: int
    step_type: str
    agent_run_id: str | None
    logical_action_id: str | None
    arguments_hash: str | None
    status: str | None
    error_code: str | None
    tool_name: str | None
    policy_decision: str | None


class EvaluationEvidenceFailureLabelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    step_orders: list[int]


class EvaluationCaseBudgetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Literal["CNY"]
    limit_amount: Decimal
    reserved_amount: Decimal
    settled_amount: Decimal
    available_amount: Decimal


class EvaluationCaseEvidenceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    case_id: str
    case_key: str | None
    category: str | None
    variant_label: str | None
    task_success: EvaluationEvidenceTaskSuccessResponse
    evidence_level: str | None
    execution_cleanup_status: str | None
    termination_reason: str | None
    episode: EvaluationEvidenceEpisodeResponse | None
    budget: EvaluationCaseBudgetResponse | None = None
    steps: list[EvaluationEvidenceStepResponse]
    failure_labels: list[EvaluationEvidenceFailureLabelResponse]


class EvaluationComparisonCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline_variant_id: UUID
    candidate_variant_id: UUID


class PairedSuccessCase(BaseModel):
    case_key: str
    delta: float | None
    matched_repetitions: int
    planned_repetitions: int
    baseline_missing: int
    candidate_missing: int


class PairedSuccessInterval(BaseModel):
    method: Literal["paired_bootstrap"]
    lower: float
    upper: float
    bootstrap_count: int


class PairedSuccessResponse(BaseModel):
    run_id: UUID
    baseline_variant_id: UUID
    candidate_variant_id: UUID
    method_version: Literal["matched_repetitions_v1"]
    pair_count: int
    planned_repetitions: int
    missing_repetitions: int
    delta: float | None
    interval: PairedSuccessInterval | None
    cases: list[PairedSuccessCase]


class EvaluationComparisonResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    experiment_run_id: UUID
    baseline_variant_id: UUID
    candidate_variant_id: UUID
    metric_snapshot_id: UUID | None
    metric_snapshot_hash: str | None
    baseline_variant_hash: str | None
    candidate_variant_hash: str | None
    evaluator_manifest_hash: str | None
    comparison_hash: str | None
    status: str
    evaluator_versions: dict[str, Any]
    metrics: dict[str, Any]
    missing_pairs: int
    paired_pairs: int
    created_by: UUID | None
    created_at: datetime


class EvaluationAblationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    comparison_id: UUID
    experiment_run_id: UUID
    baseline_variant_id: UUID
    candidate_variant_id: UUID
    factor: str
    changed_paths: list[str]
    baseline_factor_hash: str = Field(min_length=64, max_length=64)
    candidate_factor_hash: str = Field(min_length=64, max_length=64)
    analysis_hash: str = Field(min_length=64, max_length=64)
    created_by: UUID
    created_at: datetime


class EvaluationReleaseGatePolicyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4_000)
    policy_json: dict[str, Any]


class EvaluationReleaseGatePolicyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    description: str | None
    policy_json: dict[str, Any]
    policy_hash: str = Field(min_length=64, max_length=64)
    created_by: UUID
    created_at: datetime


class EvaluationReleaseGateCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: UUID


class EvaluationReleaseGateDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    comparison_id: UUID
    policy_id: UUID
    status: str
    rule_results: list[dict[str, Any]]
    reasons: list[str]
    comparison_hash: str = Field(min_length=64, max_length=64)
    policy_hash: str = Field(min_length=64, max_length=64)
    decision_hash: str = Field(min_length=64, max_length=64)
    created_by: UUID
    created_at: datetime


__all__ = [
    "EvaluationDatasetCreateRequest",
    "EvaluationDatasetItemRequest",
    "EvaluationDatasetItemResponse",
    "EvaluationDatasetResponse",
    "EvaluationDatasetVersionCreateRequest",
    "EvaluationDatasetVersionDetailResponse",
    "EvaluationDatasetVersionResponse",
    "EvaluationExperimentCreateRequest",
    "EvaluationExperimentDetailResponse",
    "EvaluationExperimentResponse",
    "EvaluationExperimentRunResponse",
    "EvaluationExperimentRunProgressResponse",
    "EvaluationComparisonCreateRequest",
    "EvaluationComparisonResponse",
    "EvaluationAblationResponse",
    "EvaluationReleaseGatePolicyCreateRequest",
    "EvaluationReleaseGatePolicyResponse",
    "EvaluationReleaseGateCreateRequest",
    "EvaluationReleaseGateDecisionResponse",
    "EvaluationExperimentVariantCreateRequest",
    "EvaluationExperimentVariantResponse",
    "PricingSnapshotCreateRequest",
    "PricingSnapshotResponse",
]


class EvaluationDatasetListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[EvaluationDatasetResponse]
    total: int


class EvaluationExperimentListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[EvaluationExperimentResponse]
    total: int
