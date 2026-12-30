from __future__ import annotations

from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from packages.core.evidence_limits import MAX_EVIDENCE_EXCERPT_CHARS
from packages.core.http.quota_policy import WorkspaceQuotaPolicy

DEFAULT_AUTH_JWT_SECRET = "local-dev-only-change-me-32-characters"
EXAMPLE_AUTH_JWT_SECRET = "replace-with-your-own-generated-local-secret"
DEVELOPMENT_ENVIRONMENTS = frozenset({"local", "test", "testing", "development", "dev"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENTHUB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "agenthub-api"
    coach_project_strategy: Literal[
        "current",
        "progressive",
        "measured",
        "bound",
        "scoped_oral",
        "evidence_oral",
        "verified_oral",
        "aligned_oral",
    ] = "current"
    environment: str = "local"
    log_level: str = "INFO"
    otlp_traces_endpoint: str = ""
    prometheus_enabled: bool = False
    prometheus_bearer_token: SecretStr | None = None
    testing: bool = False
    test_queue: str | None = None
    process_role: Literal["api", "worker", "beat"] = "api"
    credential_master_key: str | None = Field(default=None, repr=False, exclude=True)
    credential_previous_master_keys: tuple[SecretStr, ...] = Field(
        default=(), repr=False, exclude=True
    )
    credential_allow_legacy_plaintext: bool = False
    database_url: str = Field(
        default="postgresql+asyncpg://agenthub:agenthub@localhost:5432/agenthub",
        repr=False,
        exclude=True,
    )
    workspace_rls_enabled: bool = False
    rls_control_database_url: SecretStr | None = None
    rls_worker_database_url: SecretStr | None = None
    db_pool_size: int = Field(default=10, ge=1, le=200)
    db_max_overflow: int = Field(default=20, ge=0, le=500)
    db_pool_timeout: float = Field(default=3.0, gt=0, le=120.0)
    db_pool_recycle: int = Field(default=1800, ge=30, le=86_400)
    db_command_timeout: float = Field(default=30.0, gt=0, le=600.0)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False, exclude=True)
    qdrant_url: str = "http://localhost:6333"
    # Optional administrator-owned local artifact. Never a user-supplied URL,
    # and only new publications with context_policy read it.
    model_context_catalog_path: str | None = None
    # Local, digest-pinned DeepSeek V4.1 tokenizer asset. No network download is
    # attempted; absent or invalid assets keep v2 summary dispatch disabled.
    summary_deepseek_v41_tokenizer_path: Path | None = None
    # Operator-owned provider egress exception list. These CIDRs apply to every
    # tenant and are never derived from an API key, environment name, or
    # published AgentVersion spec. Empty means only globally routable DNS
    # answers are accepted.
    model_provider_private_cidrs: tuple[str, ...] = ()
    knowledge_qdrant_collection: str = "agenthub_knowledge"
    knowledge_office_enabled: bool = False
    knowledge_pdf_mode: Literal["plain", "layout", "layout_ocr"] = "plain"
    knowledge_ocr_language: str = Field(default="eng", pattern=r"^[a-zA-Z0-9_+]{1,64}$")
    knowledge_sparse_mode: Literal["log_tf", "bm25"] = "log_tf"
    knowledge_bm25_k1: float = Field(default=1.2, gt=0, le=100)
    knowledge_bm25_b: float = Field(default=0.75, ge=0, le=1)
    knowledge_bm25_avgdl: float = Field(default=256.0, ge=1, le=1e9)
    knowledge_dense_vector_size: int = Field(default=1024, ge=1, le=4096)
    knowledge_embedding_provider: str = "local"
    knowledge_embedding_model: str = "BAAI/bge-m3"
    knowledge_embedding_device: str = "auto"
    knowledge_embedding_api_base_url: str | None = None
    knowledge_embedding_api_key: str | None = Field(default=None, repr=False, exclude=True)
    knowledge_embedding_api_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    knowledge_vector_cache_enabled: bool = True
    knowledge_embedding_batch_size: int = Field(default=8, ge=1, le=128)
    knowledge_reranker_provider: str = "local"
    knowledge_reranker_model: str = "BAAI/bge-reranker-v2-m3"
    knowledge_reranker_device: str = "auto"
    knowledge_reranker_api_base_url: str | None = None
    knowledge_reranker_api_key: str | None = Field(default=None, repr=False, exclude=True)
    knowledge_reranker_api_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    knowledge_reranker_batch_size: int = Field(default=8, ge=1, le=64)
    knowledge_qdrant_timeout_seconds: float = Field(default=10, gt=0, le=120)
    knowledge_rrf_k: int = Field(default=60, ge=1, le=10_000)
    # Evidence whose rerank score falls below this is dropped, so a question the
    # corpus cannot answer yields an empty evidence set instead of the six
    # least-bad chunks. Off by default on purpose: the usable value is a
    # property of a corpus, not a constant, and the usable *window* is narrow.
    # Measured on a 60-document enterprise corpus: the strongest unanswerable
    # question scored +0.1038 and the weakest answerable one +0.1483, so the
    # whole window is 0.04 wide. Calibrate against the weakest score of any
    # document a real question needs -- not against top-1 scores, which are far
    # higher and suggest a margin that is not there. At +0.13 this corpus
    # rejected 10/10 unanswerable questions and lost no answerable one; at
    # +1.0, still well under the weakest top-1, it silently lost three.
    knowledge_min_rerank_score: float | None = Field(default=None, ge=-100, le=100)
    # Subtracted from the rerank score of a chunk whose document has been
    # superseded. A penalty rather than a filter: "what did the old policy
    # say" is a legitimate question, and filtering would make it unanswerable.
    #
    # Off by default because measurement says a constant cannot do this job:
    # on the corpus above, the score gaps of questions wanting the current
    # version (1.07, 0.10) interleave with those wanting the retired one
    # (0.87, 0.15, 1.83), so no value separates them -- 2.0 fixed two cases and
    # broke three. Worse, it interacts with the floor: demoting a retired
    # document pushes correct evidence below the unanswerable questions, which
    # inverts the separation the floor depends on. Enable it only on a corpus
    # where a retired document is never the answer, and not with a floor.
    # Version *selection* belongs to the model, which sees the question: the
    # ``superseded`` and ``effective_date`` fields on every search_knowledge
    # row answered 4/4 of these cases that the ranking layer could not.
    knowledge_superseded_rank_penalty: float = Field(default=0.0, ge=0, le=100)
    receipt_endpoints: dict[UUID, str] = Field(default_factory=dict)
    # Explicit assertion that the workspace's HTTPS ledger is unique per action/key
    # and serves only the ticket_ref protocol. No automatic action reconciliation.
    adaptive_ticket_workspaces: frozenset[UUID] = frozenset()
    paired_ticket_workspaces: frozenset[UUID] = frozenset()
    mcp_receipt_workspaces: frozenset[UUID] = frozenset()
    blob_root: str = "data/blobs"
    knowledge_max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    knowledge_ingestion_lease_seconds: int = Field(default=300, ge=5, le=86_400)
    knowledge_ingestion_lease_renewal_seconds: int = Field(default=30, ge=1, le=3_600)
    knowledge_ingestion_enqueue_grace_seconds: int = Field(default=30, ge=0, le=86_400)
    knowledge_parser_timeout_seconds: float = Field(default=60, gt=0, le=3_600)
    knowledge_max_pdf_pages: int = Field(default=500, ge=1, le=100_000)
    knowledge_max_parsed_chars: int = Field(default=2_000_000, ge=1, le=50_000_000)
    knowledge_chunk_size_chars: int = Field(default=1_200, ge=1, le=100_000)
    knowledge_chunk_overlap_chars: int = Field(default=200, ge=0, le=99_999)
    knowledge_qa_max_evidence_chars: int = Field(default=16_000, ge=1_000, le=100_000)
    knowledge_qa_contextual_abstention: bool = False
    knowledge_qa_answer_contract_v1: bool = False
    knowledge_ingestion_max_attempts: int = Field(default=3, ge=1, le=100)
    knowledge_ingestion_retry_base_seconds: int = Field(default=30, ge=1, le=86_400)
    knowledge_reconciliation_batch_size: int = Field(default=100, ge=1, le=10_000)
    # Off by default because warming downloads ~3.3GB of weights the first time,
    # which is not what someone running the API to look at a settings page wants.
    # Deployments that serve `search_knowledge` should turn it on -- see
    # `warm_retrieval_components` for what the first query costs without it.
    knowledge_warm_models_on_start: bool = False
    # Opt-in Onyx source-section selection (retrieval_config key
    # `evidence_set_selector: "onyx_v1"`). Both values must be set for the
    # selector to exist; otherwise every opt-in version degrades to the
    # original ranking with a trace marker instead of erroring.
    knowledge_onyx_selector_base_url: str | None = None
    knowledge_onyx_selector_api_key: str | None = Field(default=None, repr=False, exclude=True)
    knowledge_onyx_selector_model: str = "deepseek-v4.1-flash-1017"
    knowledge_onyx_selector_timeout_seconds: float = Field(default=30, gt=0, le=300)
    mcp_tool_error_hints_enabled: bool = False
    mcp_connection_qps: int = Field(default=0, ge=0, le=1000)
    mcp_connection_qps_backend: Literal["local", "redis", "redis-guarded"] = "local"
    # MEM-05: opt in on Beat and worker. One batch of shared/private scopes per workspace.
    memory_governance_workspaces: frozenset[UUID] = frozenset()
    memory_governance_batch_size: int = Field(default=50, ge=1, le=100)
    memory_semantic_enabled: bool = False
    thread_history_semantic_enabled: bool = False
    approval_dual_high_risk: bool = False
    approval_webhook_enabled: bool = False
    approval_webhooks: dict[UUID, dict[str, SecretStr]] = Field(
        default_factory=dict, repr=False, exclude=True
    )
    approval_webhook_batch_size: int = Field(default=50, ge=1, le=500)
    approval_webhook_workspace_id: UUID | None = None
    approval_webhook_url: SecretStr | None = None
    approval_webhook_secret: SecretStr | None = None
    approval_ttl_seconds: int = Field(default=3_600, ge=60, le=31_536_000)
    approval_reconciliation_batch_size: int = Field(default=100, ge=1, le=10_000)
    approval_reconciliation_stale_seconds: int = Field(default=300, ge=30, le=86_400)
    evaluation_runner_lease_seconds: int = Field(default=300, ge=5, le=86_400)
    evaluation_runner_heartbeat_seconds: int = Field(default=30, ge=1, le=86_400)
    evaluation_enqueue_grace_seconds: int = Field(default=30, ge=0, le=86_400)
    evaluation_reconciliation_batch_size: int = Field(default=100, ge=1, le=10_000)
    evaluation_sandbox_workspace_ids: frozenset[UUID] = frozenset()
    # Local deployment evidence. Never take a budget attestation from a dataset or tenant API.
    evaluation_case_budget_attestations_path: Path | None = None
    # Remote MCP egress. The defaults are the safe ones: private targets are
    # refused, and every remote call is bounded in time and in size. Loosening
    # any of these is an explicit operator decision, never an inference from
    # the environment name.
    mcp_allow_private_targets: bool = False
    mcp_connect_timeout_seconds: float = Field(default=5, gt=0, le=60)
    mcp_request_timeout_seconds: float = Field(default=30, gt=0, le=300)
    mcp_discovery_max_tools: int = Field(default=200, ge=1, le=10_000)
    mcp_discovery_max_schema_bytes: int = Field(default=65_536, ge=1_024, le=8_388_608)
    mcp_discovery_max_payload_bytes: int = Field(default=2_097_152, ge=4_096, le=33_554_432)
    # A tool result goes straight into a model's context, so this bounds what a
    # remote server can spend of a run's context budget in one answer.
    mcp_tool_result_max_bytes: int = Field(default=1_048_576, ge=1_024, le=8_388_608)
    # Deployment-owned binding for signing workspace context for literature-mcp.
    mcp_context_trusted_connection_id: UUID | None = None
    mcp_context_trusted_endpoint_url: str | None = None
    langfuse_enabled: bool = False
    request_id_header: str = "X-Request-ID"
    dependencies_token: SecretStr | None = None
    ready_timeout_ms: int = Field(default=2000, ge=50, le=10_000)
    sse_heartbeat_seconds: float = Field(default=15, gt=0, le=120)
    # How long a run may go unwatched before it is aborted. A run used to die
    # the instant its SSE consumer disconnected; this is the window in which a
    # client can reconnect (GET .../runs/{id}/stream?after_sequence=N) and take
    # the stream back. Bounded above so "nobody is coming back" still ends the
    # run rather than leaking an executor.
    run_stream_grace_seconds: float = Field(default=60, ge=0, le=3_600)
    # Execute runs in the Celery worker instead of inside the API process.
    # Off by default: Playground runs are single-shot debugging and must keep
    # their current in-process latency and behaviour exactly.
    run_execution_in_worker: bool = False
    run_execution_lease_seconds: int = Field(default=180, ge=2, le=3_600)
    run_execution_lease_renew_seconds: float = Field(default=30.0, gt=0.2, le=600.0)
    approval_reconciliation_interval_seconds: float = Field(default=30.0, gt=0.5, le=3_600.0)
    celery_visibility_timeout_seconds: int = Field(default=3600, ge=5, le=86_400)
    # PLAT-07: shared API / Beat / worker allowlist. Empty keeps direct reads.
    run_metrics_hourly_workspaces: tuple[UUID, ...] = ()
    run_metrics_hourly_batch_hours: int = Field(default=24, ge=1, le=168)
    # Opt-in in-process O(1) zero-IO admission backpressure for run creation/streaming.
    # Off by default to preserve existing test and local development behaviour.
    # AGENTHUB_WORKSPACE_QUOTAS is a JSON array. Only an absent policy disables it.
    workspace_quotas: tuple[WorkspaceQuotaPolicy, ...] | None = None
    workspace_quota_lease_ms: int = Field(default=30000, ge=300, le=86400000)
    run_admission_enabled: bool = False
    run_admission_max_inflight: int = Field(default=32, ge=1, le=10_000)
    run_admission_max_queue_depth: int = Field(default=64, ge=0, le=100_000)
    run_admission_queue_timeout_ms: int = Field(default=500, ge=1, le=60_000)
    run_admission_retry_after_seconds: int = Field(default=1, ge=1, le=300)
    auth_jwt_secret: str = Field(
        default=DEFAULT_AUTH_JWT_SECRET, min_length=32, repr=False, exclude=True
    )
    auth_access_token_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    auth_refresh_token_ttl_seconds: int = Field(default=2_592_000, ge=300, le=31_536_000)
    auth_allowed_origins: tuple[str, ...] = ()
    auth_refresh_cookie_name: str = "agenthub_refresh"
    auth_refresh_cookie_path: str = "/api/v1/auth"
    auth_refresh_cookie_samesite: Literal["lax", "strict"] = "lax"
    auth_cookie_secure: bool | None = None

    @field_validator("model_provider_private_cidrs", mode="before")
    @classmethod
    def validate_model_provider_private_cidrs(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str | bytes) or not isinstance(value, tuple | list):
            raise ValueError("model provider private CIDRs must be a sequence")
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str) or "/" not in item or item != item.strip():
                raise ValueError("model provider private CIDRs must be strict CIDRs")
            try:
                network = ip_network(item, strict=True)
            except ValueError:
                raise ValueError("model provider private CIDR is invalid") from None
            normalized.append(str(network))
        return tuple(normalized)

    def validate_service_keys(self) -> None:
        """Check service credentials at startup, never during offline migrations."""
        if self.testing or self.environment.lower() in DEVELOPMENT_ENVIRONMENTS:
            return
        from base64 import urlsafe_b64decode, urlsafe_b64encode

        keys = [
            self.credential_master_key or "",
            *(key.get_secret_value() for key in self.credential_previous_master_keys),
        ]
        try:
            if (
                len(keys) <= 8
                and len(keys) == len(set(keys))
                and self.auth_jwt_secret not in keys
                and all(
                    len(key) == 44
                    and len(raw := urlsafe_b64decode(key)) == 32
                    and urlsafe_b64encode(raw).decode("ascii") == key
                    for key in keys
                )
            ):
                return
        except (ValueError, UnicodeError):
            pass
        raise RuntimeError(
            "Configure AGENTHUB_CREDENTIAL_MASTER_KEY and distinct canonical service keys"
        )

    @field_validator("auth_allowed_origins")
    @classmethod
    def validate_browser_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        from urllib.parse import urlsplit

        for origin in origins:
            parsed = urlsplit(origin)
            if (
                not origin.isascii()
                or any(ord(c) < 33 or ord(c) == 127 or c in "*\\,@?#" for c in origin)
                or not parsed.hostname
                or parsed.scheme not in {"http", "https"}
                or parsed.netloc.endswith(":")
                or parsed.port == 0
                or parsed.path
                or (
                    parsed.scheme == "http"
                    and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                )
            ):
                raise ValueError("Expected an exact HTTPS or loopback browser origin.")
        return origins

    @field_validator("workspace_quotas")
    @classmethod
    def validate_workspace_quotas(cls, policies):
        if policies is not None and (
            not policies or len({p.workspace_id for p in policies}) != len(policies)
        ):
            raise ValueError("Workspace quotas must be non-empty and unique per workspace")
        return policies

    @model_validator(mode="after")
    def validate_knowledge_ingestion_settings(self) -> Settings:
        if self.knowledge_chunk_overlap_chars >= self.knowledge_chunk_size_chars:
            raise ValueError("knowledge chunk overlap must be smaller than chunk size")
        if self.knowledge_chunk_size_chars > MAX_EVIDENCE_EXCERPT_CHARS:
            raise ValueError(
                "knowledge chunk size must not exceed the evidence excerpt cap "
                f"({MAX_EVIDENCE_EXCERPT_CHARS} chars), or every chunk silently "
                "loses its tail in the tool return and evidence registry"
            )
        if self.knowledge_ingestion_lease_renewal_seconds >= self.knowledge_ingestion_lease_seconds:
            raise ValueError("knowledge lease renewal must be shorter than lease duration")
        if self.knowledge_embedding_device not in {"auto", "cpu", "cuda"}:
            raise ValueError("knowledge embedding device must be auto, cpu, or cuda")
        if self.knowledge_reranker_device not in {"auto", "cpu", "cuda"}:
            raise ValueError("knowledge reranker device must be auto, cpu, or cuda")
        if self.evaluation_runner_heartbeat_seconds >= self.evaluation_runner_lease_seconds:
            raise ValueError("evaluation runner heartbeat must be shorter than lease duration")
        if self.mcp_connect_timeout_seconds > self.mcp_request_timeout_seconds:
            raise ValueError("mcp connect timeout must not exceed the overall request timeout")
        if self.mcp_discovery_max_schema_bytes > self.mcp_discovery_max_payload_bytes:
            raise ValueError("mcp per-tool schema budget must fit inside the payload budget")
        if (
            self.environment.lower() not in DEVELOPMENT_ENVIRONMENTS
            and self.process_role == "api"
            and self.auth_jwt_secret in {DEFAULT_AUTH_JWT_SECRET, EXAMPLE_AUTH_JWT_SECRET}
        ):
            raise ValueError(
                "AGENTHUB_AUTH_JWT_SECRET must be explicitly configured outside "
                "local/test/development"
            )
        return self

    @model_validator(mode="after")
    def validate_workspace_rls(self) -> Settings:
        if not self.workspace_rls_enabled:
            return self
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError

        def endpoint(value: str, role: str) -> tuple[str, int, str]:
            try:
                url = make_url(value)
                if (
                    url.drivername == "postgresql+asyncpg"
                    and url.username == role
                    and url.host
                    and url.database
                    and not (set(url.query) - {"ssl"})
                ):
                    return url.host, url.port or 5432, url.database
            except (ValueError, ArgumentError):
                pass
            raise ValueError(f"Workspace RLS requires an explicit asyncpg URL for {role}")

        target = endpoint(self.database_url, "agenthub_workspace")
        for role, secret in (
            ("agenthub_control", self.rls_control_database_url),
            ("agenthub_worker", self.rls_worker_database_url),
        ):
            if secret is None:
                if self.process_role == "worker":
                    raise ValueError(f"Missing worker database URL for {role}")
            elif endpoint(secret.get_secret_value(), role) != target:
                raise ValueError("RLS roles must target the same PostgreSQL database")
        return self

    @property
    def database_sync_url(self) -> str:
        if self.database_url.startswith("postgresql+asyncpg://"):
            return self.database_url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
        return self.database_url

    @property
    def refresh_cookie_secure(self) -> bool:
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.environment.lower() not in DEVELOPMENT_ENVIRONMENTS


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
