from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from packages.agent_runtime.context_policy import normalize_context_policy_request
from packages.agent_runtime.runtime_config import (
    DEFAULT_OFFLOAD_THRESHOLD_BYTES,
    MAX_OFFLOAD_THRESHOLD_BYTES,
    MAX_RUN_COST_LIMIT_MICRO_USD,
    MAX_RUNTIME_LIMITS,
    ResearchSubagentsConfig,
    SubagentsConfig,
    extractor_profile_id,
)
from packages.knowledge.contracts import EvidenceSelector, QueryRewrite, RetrievalStrategy


class AgentReleaseEnableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: UUID


class AgentReleaseTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation_id: UUID
    expected_active_version_id: UUID
    reason: str = Field(min_length=1, max_length=1000)


class AgentReleaseActivateRequest(AgentReleaseTransitionRequest):
    candidate_version_id: UUID
    run_id: UUID
    comparison_id: UUID
    decision_id: UUID


class AgentReleaseTransitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    operation_id: UUID
    kind: Literal["ACTIVATE", "ROLLBACK"]
    from_version_id: UUID
    to_version_id: UUID
    gate_decision_id: UUID | None
    actor_user_id: UUID
    reason: str
    created_at: datetime


class AgentReleaseResponse(BaseModel):
    active_version_id: UUID | None
    policy_id: UUID | None
    last_transition: AgentReleaseTransitionResponse | None
    can_manage: bool


class ModelRetryPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=1, ge=1, le=5)


class RetrievalConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retrieval_strategy: RetrievalStrategy | None = None
    embedding_model: str | None = None
    sparse_model: str | None = None
    sparse_mode: Literal["log_tf", "bm25"] | None = None
    bm25_k1: float | None = Field(default=None, gt=0, le=100, strict=True)
    bm25_b: float | None = Field(default=None, ge=0, le=1, strict=True)
    bm25_avgdl: float | None = Field(default=None, ge=1, le=1e9, strict=True)
    reranker_model: str | None = None
    dense_top_k: int | None = Field(default=None, ge=1)
    sparse_top_k: int | None = Field(default=None, ge=1)
    candidate_top_k: int | None = Field(default=None, ge=1)
    final_top_k: int | None = Field(default=None, ge=1)
    rerank_top_k: int | None = Field(default=None, ge=1, le=100, strict=True)
    max_chunks_per_document: int | None = Field(default=None, ge=1, le=100, strict=True)
    context_budget_bytes: int | None = Field(default=None, ge=2, le=64_000, strict=True)
    evidence_projection: Literal["compact_v1"] | None = None
    paper_answer_policy: (
        Literal["verified_quotes_v1", "sentence_ids_v1", "sentence_ids_v2"] | None
    ) = None
    query_rewrite: QueryRewrite | None = None
    rerank_method: Literal["sentence_evidence_v1"] | None = None
    evidence_set_selector: EvidenceSelector | None = None
    per_hop_complementary: bool | None = None


class ContextBudgetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reserved_output_tokens: int | None = Field(default=None, ge=1, strict=True)
    max_retrieval_tokens: int | None = Field(default=None, ge=1, strict=True)
    max_tool_result_tokens: int | None = Field(default=None, ge=1, strict=True)


class MemoryConfigRequest(BaseModel):
    """Per-agent memory switches.

    Creating a draft without this block enables user-scoped long-term memory.
    An explicit empty block disables both features. Historical published
    versions without a scope retain their original shared or disabled behavior.
    ``selection_policy`` is an explicit opt-in inside long-term memory. Leaving it out preserves the
    legacy selector output unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    active_scope_tags: (
        Annotated[list[str], Field(max_length=16, strict=True)] | SkipJsonSchema[None]
    ) = Field(default_factory=lambda: None)
    thread_history_search: bool = False
    scope: Literal["USER", "AGENT"] | None = None
    long_term_memory: bool = False
    extractor_model_profile_id: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    max_memory_tokens: int | None = Field(default=None, ge=1, strict=True)
    max_memory_tokens_source: Literal["UNSET", "DEFAULT", "CUSTOM"] | None = None
    selection_policy: Literal["lexical_overlap_v1", "hybrid_v1"] | None = None

    @model_validator(mode="after")
    def validate_budget_intent(self) -> MemoryConfigRequest:
        if "extractor_model_profile_id" in self.model_fields_set:
            self.extractor_model_profile_id = extractor_profile_id(
                self.extractor_model_profile_id, enabled=self.long_term_memory
            )
        if "active_scope_tags" in self.model_fields_set:
            from packages.agent_runtime.runtime_config import active_memory_tags

            self.active_scope_tags = active_memory_tags(
                self.active_scope_tags, enabled=self.long_term_memory
            )
        source = self.max_memory_tokens_source
        if source is None:
            source = "CUSTOM" if self.max_memory_tokens is not None else "UNSET"
        if (source == "CUSTOM") != (self.max_memory_tokens is not None):
            raise ValueError("memory source and explicit budget conflict")
        if self.max_memory_tokens is not None and not self.long_term_memory:
            raise ValueError("memory budget requires long_term_memory")
        if self.selection_policy is not None and not self.long_term_memory:
            raise ValueError("memory selection policy requires long_term_memory")
        self.max_memory_tokens_source = source
        return self


class ContextPolicyRequest(BaseModel):
    """An explicit request for the versioned adaptive input policy."""

    model_config = ConfigDict(extra="forbid")

    policy_version: Literal["adaptive_context_v1"]
    preset: Literal[
        "MINI_16K",
        "STANDARD_32K",
        "GENERAL_64K",
        "LONG_DOCUMENT_128K",
        "EXTENDED_256K",
    ] = "GENERAL_64K"
    workspace_input_limit: int | None = Field(default=None, ge=1, strict=True)
    workspace_input_limit_source: Literal["UNSET", "DEFAULT", "CUSTOM"] | None = None
    soft_trigger_percent: int = Field(default=70, ge=10, le=95, strict=True)
    hard_trigger_percent: int = Field(default=85, ge=15, le=100, strict=True)
    target_percent: int = Field(default=55, ge=5, le=90, strict=True)
    retained_recent_turns: int | None = Field(default=None, ge=0, le=50, strict=True)
    max_history_groups: int | None = Field(default=None, ge=16, le=4096, strict=True)
    safety_reserve_percent: int | None = Field(default=None, ge=0, le=30, strict=True)
    safety_reserve_tokens: int | None = Field(default=None, ge=0, le=65536, strict=True)
    counter_id: Literal["approx_language_v1"] = "approx_language_v1"

    @model_validator(mode="after")
    def validate_policy_intent(self) -> ContextPolicyRequest:
        if not (
            0 < self.target_percent < self.soft_trigger_percent < self.hard_trigger_percent <= 100
        ):
            raise ValueError(
                f"trigger percentages must satisfy target ({self.target_percent}) < "
                f"soft ({self.soft_trigger_percent}) < hard ({self.hard_trigger_percent})"
            )
        normalized = normalize_context_policy_request(self.model_dump(exclude_none=True))
        self.workspace_input_limit_source = normalized["workspace_input_limit_source"]
        return self


class SummaryPolicyRequest(BaseModel):
    """Explicit opt-in for deterministic, source-grounded thread summaries."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    policy_version: Literal["thread_summary_policy_v1"] = "thread_summary_policy_v1"
    prompt_version: Literal["summary_candidate_zh_v1"] = "summary_candidate_zh_v1"
    validator_version: Literal["summary_mechanical_v1"] = "summary_mechanical_v1"
    tokenizer_id: Literal["approx_language_v1"] = "approx_language_v1"
    tokenizer_version: int = Field(default=1, ge=1, le=1, strict=True)
    soft_trigger_percent: int = Field(default=70, ge=70, le=70, strict=True)
    hard_trigger_percent: int = Field(default=85, ge=85, le=85, strict=True)
    target_percent: int = Field(default=55, ge=55, le=55, strict=True)

    @model_validator(mode="after")
    def validate_explicit_opt_in(self) -> SummaryPolicyRequest:
        if self.enabled is not True:
            raise ValueError("summary_policy must be explicitly enabled")
        return self


class ToolOutputOffloadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    threshold_bytes: int = Field(
        default=DEFAULT_OFFLOAD_THRESHOLD_BYTES, strict=True, ge=1, le=MAX_OFFLOAD_THRESHOLD_BYTES
    )


class RuntimeConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int | None = Field(default=None, ge=1, le=MAX_RUNTIME_LIMITS["max_steps"])
    max_tool_calls: int | None = Field(default=None, ge=1, le=MAX_RUNTIME_LIMITS["max_tool_calls"])
    max_identical_calls: int | None = Field(
        default=None, ge=1, le=MAX_RUNTIME_LIMITS["max_identical_calls"]
    )
    max_parallel_reads: int | None = Field(
        default=None, ge=1, le=MAX_RUNTIME_LIMITS["max_parallel_reads"]
    )
    # Per-run spend ceiling in micro-USD (1_000_000 == USD 1.00). ``None``
    # leaves the run uncapped, which is what every agent published before this
    # field existed has.
    max_cost_micro_usd: int | None = Field(default=None, ge=1, le=MAX_RUN_COST_LIMIT_MICRO_USD)
    context_budget: ContextBudgetRequest | None = None
    allocation_profile: Literal["legacy", "chat_v1", "rag_v1", "tool_v1"] | SkipJsonSchema[None] = (
        Field(default_factory=lambda: None)
    )
    context_budget_sources: (
        dict[
            Literal["reserved_output_tokens", "max_retrieval_tokens", "max_tool_result_tokens"],
            Literal["UNSET", "DEFAULT", "CUSTOM"],
        ]
        | None
    ) = None
    memory: MemoryConfigRequest | None = None
    tool_output_offload: ToolOutputOffloadRequest | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    deferred_tool_threshold: (
        Annotated[int, Field(strict=True, ge=1, le=256)] | SkipJsonSchema[None]
    ) = Field(default_factory=lambda: None)
    max_wall_seconds: Annotated[int, Field(strict=True, ge=1, le=86400)] | SkipJsonSchema[None] = (
        Field(default_factory=lambda: None)
    )
    tool_loop_repetitions: Annotated[int, Field(strict=True, ge=2, le=8)] | SkipJsonSchema[None] = (
        Field(default_factory=lambda: None)
    )
    working_state_enabled: StrictBool | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    subagents: SubagentsConfig | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    research_subagents: ResearchSubagentsConfig | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    token_calibration_enabled: StrictBool | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    context_policy: ContextPolicyRequest | None = None
    history_policy: Literal["deterministic_history_v1"] | None = None
    summary_policy: SummaryPolicyRequest | None = None
    analysis_answer_policy: Literal["grounded_table_v1", "grounded_table_v2"] | None = None
    support_answer_policy: Literal["support_facts_v1"] | None = None

    @field_validator(
        "allocation_profile",
        "tool_output_offload",
        "token_calibration_enabled",
        "deferred_tool_threshold",
        "max_wall_seconds",
        "tool_loop_repetitions",
        "working_state_enabled",
        "research_subagents",
        "subagents",
    )
    @classmethod
    def reject_null_opt_ins(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit the setting or supply a non-null value")
        return value

    @model_validator(mode="after")
    def validate_summary_prerequisites(self) -> RuntimeConfigRequest:
        if (
            self.research_subagents is not None
            and self.research_subagents.enabled
            and self.support_answer_policy is not None
        ):
            raise ValueError("Research delegation is unavailable for Support")
        if self.summary_policy is not None and (
            self.context_policy is None or self.history_policy != "deterministic_history_v1"
        ):
            raise ValueError("summary_policy requires context_policy and deterministic_history_v1")
        return self


class WikiBindingRequest(BaseModel):
    """Draft-level Wiki binding.

    ``null`` (a cleared binding) publishes byte-identically to a version
    published before Wiki binding existed. ``PINNED`` names one published
    compilation; ``LATEST`` resolves once at publish time.
    """

    model_config = ConfigDict(extra="forbid")

    knowledge_base_id: UUID
    binding_mode: Literal["PINNED", "LATEST"]
    wiki_publication_id: UUID | None = None


class WikiBindingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    workspace_id: UUID
    agent_id: UUID
    knowledge_base_id: UUID
    binding_mode: Literal["PINNED", "LATEST"]
    wiki_publication_id: UUID | None
    publication_hash: str | None


class AgentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str = Field(min_length=1)
    prompt_version: int = Field(default=1, ge=1)
    model_profile_id: UUID
    knowledge_binding_mode: Literal["PINNED", "LATEST"] = "PINNED"
    model_retry_policy: ModelRetryPolicyRequest = Field(default_factory=ModelRetryPolicyRequest)
    retrieval_config: RetrievalConfigRequest = Field(default_factory=RetrievalConfigRequest)
    runtime_config: RuntimeConfigRequest = Field(default_factory=RuntimeConfigRequest)


class AgentPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str | None = Field(default=None, min_length=1)
    prompt_version: int | None = Field(default=None, ge=1)
    model_profile_id: UUID | None = None
    knowledge_binding_mode: Literal["PINNED", "LATEST"] | None = None
    model_retry_policy: ModelRetryPolicyRequest | None = None
    retrieval_config: RetrievalConfigRequest | None = None
    runtime_config: RuntimeConfigRequest | None = None


class AgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    description: str | None
    system_prompt: str
    prompt_version: int
    model_profile_id: UUID
    knowledge_binding_mode: str
    model_retry_policy: dict[str, Any]
    retrieval_config: dict[str, Any]
    runtime_config: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class AgentVersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    agent_id: UUID
    version_number: int
    spec_schema_version: int
    resolved_spec: dict[str, Any]
    resolved_spec_hash: str = Field(min_length=64, max_length=64)
    created_at: datetime
    created_by: UUID


class AgentPreflightResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["READY"]
    agent_id: UUID
    workspace_id: UUID
    draft_updated_at: datetime
    spec_schema_version: int = Field(ge=1)
    resolved_spec_hash: str = Field(min_length=64, max_length=64)
    resolved_spec: dict[str, Any]


class AgentPublishResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_version_id: UUID
    agent_id: UUID
    version_number: int
    resolved_spec_hash: str = Field(min_length=64, max_length=64)
    created_at: datetime


class AgentMemoryResponse(BaseModel):
    """What an agent remembers, as a human is allowed to see it.

    Private entries include the caller's provenance. Shared entries omit the
    source conversation identifiers and evidence.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    workspace_id: UUID
    agent_id: UUID
    thread_id: UUID | None
    source_run_id: UUID | None
    content: str
    kind: Literal["FACT", "PREFERENCE", "DECISION", "CONSTRAINT"]
    status: Literal["ACTIVE", "SUPERSEDED", "INVALIDATED"]
    owner_user_id: UUID | None = None
    condition: str | None = None
    scope_tags: list[str] | None = None
    superseded_by_id: UUID | None
    salience: int
    provenance: dict[str, Any]
    expires_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime
    updated_at: datetime


class AgentMemoryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=400)
    kind: Literal["FACT", "PREFERENCE", "DECISION", "CONSTRAINT"] = "FACT"
    expires_at: datetime | None = None
    condition: str | None = Field(default=None, max_length=200)
    scope_tags: list[str] | None = Field(default=None, max_length=16)
    supersedes_memory_id: UUID | None = None


class AgentMemoryListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AgentMemoryResponse]
    total: int


class AgentDeriveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_version_id: UUID
    source_version_number: int
    source_resolved_spec_hash: str
    values: dict[str, Any]
