"""M4-A draft editing and immutable AgentVersion publication."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.context_allocation import (
    fixed_input_limit,
    new_publish_budget,
    resolve_allocation,
)
from packages.agent_runtime.context_policy import (
    normalize_context_policy_request,
    resolve_context_policy,
)
from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentTool,
    AgentVersion,
    AgentWikiBinding,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.runtime_config import (
    DEFAULT_CONTEXT_BUDGET,
    DEFAULT_MEMORY_CONFIG,
    DEFAULT_MEMORY_TOKENS,
    DEFAULT_RUN_COST_LIMIT_MICRO_USD,
    DEFAULT_RUNTIME_LIMITS,
    MAX_CONTEXT_BUDGET,
    MAX_RUN_COST_LIMIT_MICRO_USD,
    MAX_RUNTIME_LIMITS,
    MEMORY_EXTRACTOR_VERSION,
    active_memory_tags,
    derive_context_budget,
    derive_memory_tokens,
    extractor_profile_id,
    normalize_runtime_opt_ins,
)
from packages.agent_runtime.tool_offload import (
    READ_ARTIFACT,
    READ_TOOL_ARTIFACT,
    read_tool_artifact_definition,
)
from packages.agent_runtime.tool_revisions import validate_tool_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings, get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.contracts import EVIDENCE_SELECTORS, QUERY_REWRITES, RetrievalStrategy
from packages.knowledge.snapshots import KnowledgeSnapshotService, ResolvedKnowledgeSnapshot
from packages.knowledge.sparse_profile import SPARSE_FIELDS, SparseProfile
from packages.mcp.models import McpConnection
from packages.memory.selection_policy import SUPPORTED_MEMORY_SELECTION_POLICIES
from packages.model_gateway.adapters.local_context_catalog import (
    apply_local_context_catalog,
    load_local_context_catalog,
)
from packages.model_gateway.capabilities import CapabilityRequirements
from packages.model_gateway.context_metadata import (
    InputOutputSemantics,
    context_metadata_to_mapping,
)
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    ProviderEgress,
)
from packages.model_gateway.egress import ProviderEgressError, normalize_provider_base_url
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.profile_resolution import (
    ModelProfileResolver,
    ResolvedModelProfile,
)
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.tools.validation import validate_executable_tool_spec
from packages.wiki.models import WikiCompilation
from packages.wiki.service import WikiService

SPEC_SCHEMA_VERSION = 2
ADAPTIVE_SPEC_SCHEMA_VERSION = 3
HISTORY_SPEC_SCHEMA_VERSION = 4
SUMMARY_SPEC_SCHEMA_VERSION = 5
SUMMARY_POLICY_VERSION = "thread_summary_policy_v1"
SUMMARY_PROMPT_VERSION = "summary_candidate_zh_v1"
SUMMARY_VALIDATOR_VERSION = "summary_mechanical_v1"
SUMMARY_TOKENIZER_VERSION = 1
SUMMARY_THRESHOLD_PERCENTS: dict[str, int] = {
    "soft_trigger_percent": 70,
    "hard_trigger_percent": 85,
    "target_percent": 55,
}
_WIKI_LATEST_SCAN_BATCH = 10
_PublicationModel = tuple[tuple[ResolvedModelProfile, ...], dict[UUID, str]]
_PublicationModelResolution = tuple[
    tuple[ResolvedModelProfile, ...],
    dict[UUID, str],
    dict[UUID, ProviderEgress],
]
DEFAULT_RETRIEVAL_CONFIG: dict[str, Any] = {
    "embedding_model": "BAAI/bge-m3",
    "reranker_model": "BAAI/bge-reranker-v2-m3",
    "retrieval_strategy": RetrievalStrategy.HYBRID_RERANK.value,
    "dense_top_k": 30,
    "sparse_top_k": 30,
    "candidate_top_k": 20,
    "final_top_k": 6,
}
DEFAULT_RUNTIME_CONFIG: dict[str, Any] = {
    **DEFAULT_RUNTIME_LIMITS,
    "max_cost_micro_usd": DEFAULT_RUN_COST_LIMIT_MICRO_USD,
    "context_budget": DEFAULT_CONTEXT_BUDGET.copy(),
    "memory": DEFAULT_MEMORY_CONFIG.copy(),
}
_RUNTIME_KEYS = frozenset(DEFAULT_RUNTIME_CONFIG) | {
    "allocation_profile",
    "research_subagents",
    "subagents",
    "token_calibration_enabled",
    "deferred_tool_threshold",
    "max_wall_seconds",
    "tool_loop_repetitions",
    "working_state_enabled",
    "tool_output_offload",
    "context_policy",
    "context_budget_sources",
    "history_policy",
    "summary_policy",
    "support_answer_policy",
    "analysis_answer_policy",
}
# Validated on their own terms: neither is a step count. ``max_cost_micro_usd``
# is the one runtime key that may be ``None``; ``memory`` is a block of booleans
# with a ceiling that means nothing.
_RUNTIME_SCALAR_KEYS = _RUNTIME_KEYS - {
    "allocation_profile",
    "research_subagents",
    "subagents",
    "token_calibration_enabled",
    "deferred_tool_threshold",
    "max_wall_seconds",
    "tool_loop_repetitions",
    "working_state_enabled",
    "tool_output_offload",
    "context_budget",
    "context_budget_sources",
    "context_policy",
    "history_policy",
    "max_cost_micro_usd",
    "memory",
    "summary_policy",
    "support_answer_policy",
    "analysis_answer_policy",
}
_CONTEXT_BUDGET_KEYS = frozenset(DEFAULT_RUNTIME_CONFIG["context_budget"])
_MEMORY_KEYS = frozenset(
    (
        *DEFAULT_MEMORY_CONFIG,
        "scope",
        "extractor_model_profile_id",
        "max_memory_tokens",
        "max_memory_tokens_source",
        "selection_policy",
        "active_scope_tags",
    )
)
_CONFIGURATION_SOURCES = frozenset({"UNSET", "DEFAULT", "CUSTOM"})
_SUMMARY_POLICY_KEYS = frozenset(
    {
        "enabled",
        "policy_version",
        "prompt_version",
        "validator_version",
        "tokenizer_id",
        "tokenizer_version",
        "soft_trigger_percent",
        "hard_trigger_percent",
        "target_percent",
    }
)
_RETRIEVAL_OPTIONAL_KEYS = frozenset(
    {"rerank_top_k", "max_chunks_per_document", "context_budget_bytes"}
)
_RETRIEVAL_KEYS = (
    frozenset(DEFAULT_RETRIEVAL_CONFIG)
    | _RETRIEVAL_OPTIONAL_KEYS
    | SPARSE_FIELDS
    | {
        "evidence_projection",
        "evidence_set_selector",
        "per_hop_complementary",
        "rerank_method",
        "query_rewrite",
        "paper_answer_policy",
    }
)


@dataclass(frozen=True, slots=True)
class PublishedAgentVersion:
    id: UUID
    agent_id: UUID
    workspace_id: UUID
    version_number: int
    resolved_spec_hash: str
    created_at: Any


class AgentPublishService:
    def __init__(self, *, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def create_draft(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        name: str,
        system_prompt: str,
        model_profile_id: UUID,
        description: str | None = None,
        prompt_version: int = 1,
        knowledge_binding_mode: str = "PINNED",
        model_retry_policy: Mapping[str, Any] | None = None,
        retrieval_config: Mapping[str, Any] | None = None,
        runtime_config: Mapping[str, Any] | None = None,
    ) -> Agent:
        self._require_permission(context, "agent_create")
        workspace_id = _workspace_id(context)
        self._validate_draft_fields(
            name=name,
            system_prompt=system_prompt,
            prompt_version=prompt_version,
            knowledge_binding_mode=knowledge_binding_mode,
        )
        repository = SqlAlchemyModelGatewayRepository(session)
        if await repository.get_model_profile(context, model_profile_id) is None:
            raise _model_profile_unavailable()
        initial_runtime = dict(runtime_config or {})
        initial_memory = initial_runtime.setdefault("memory", {"long_term_memory": True})
        if isinstance(initial_memory, Mapping) and initial_memory.get("long_term_memory"):
            initial_runtime["memory"] = {"scope": "USER", **initial_memory}
        agent = Agent(
            workspace_id=workspace_id,
            name=name.strip(),
            description=description,
            system_prompt=system_prompt,
            prompt_version=prompt_version,
            model_profile_id=model_profile_id,
            knowledge_binding_mode=knowledge_binding_mode,
            model_retry_policy=_validate_retry_policy(model_retry_policy or {"max_attempts": 1}),
            retrieval_config=_validate_retrieval_config(
                retrieval_config or {},
                settings=self.settings,
            ),
            runtime_config=_validate_runtime_config(initial_runtime),
        )
        session.add(agent)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "AGENT_CREATE_FAILED", "The agent could not be created.", 409
            ) from exc
        return agent

    async def list_drafts(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        published_only: bool = False,
    ) -> list[Agent]:
        workspace_id = _workspace_id(context)
        query = select(Agent).where(Agent.workspace_id == workspace_id)
        if published_only:
            query = query.where(
                select(AgentVersion.id)
                .where(AgentVersion.workspace_id == workspace_id, AgentVersion.agent_id == Agent.id)
                .exists()
            )
        result = await session.scalars(query.order_by(Agent.created_at, Agent.id))
        return list(result)

    async def get_draft(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> Agent:
        agent = await self._load_agent(session, context, agent_id)
        if agent is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)
        return agent

    async def update_draft(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        values: Mapping[str, Any],
    ) -> Agent:
        self._require_permission(context, "agent_edit")
        agent = await self._load_agent(session, context, agent_id, for_update=True)
        if agent is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)
        allowed = {
            "name",
            "description",
            "system_prompt",
            "prompt_version",
            "model_profile_id",
            "knowledge_binding_mode",
            "model_retry_policy",
            "retrieval_config",
            "runtime_config",
        }
        if not set(values).issubset(allowed):
            raise AgentHubError("INVALID_AGENT_UPDATE", "The agent update is invalid.", 422)
        proposed = {key: getattr(agent, key) for key in allowed}
        proposed.update(values)
        self._validate_draft_fields(
            name=proposed["name"],
            system_prompt=proposed["system_prompt"],
            prompt_version=proposed["prompt_version"],
            knowledge_binding_mode=proposed["knowledge_binding_mode"],
        )
        if "model_profile_id" in values:
            repository = SqlAlchemyModelGatewayRepository(session)
            if await repository.get_model_profile(context, values["model_profile_id"]) is None:
                raise _model_profile_unavailable()
        proposed["model_retry_policy"] = _validate_retry_policy(proposed["model_retry_policy"])
        proposed["retrieval_config"] = _validate_retrieval_config(
            proposed["retrieval_config"],
            settings=self.settings,
        )
        if "runtime_config" in values:
            updated_runtime = dict(proposed["runtime_config"])
            updated_memory = updated_runtime.get("memory")
            if isinstance(updated_memory, Mapping) and updated_memory.get("long_term_memory"):
                prior = (agent.runtime_config or {}).get("memory", {})
                prior_scope = (
                    prior.get("scope", "AGENT") if prior.get("long_term_memory") else "USER"
                )
                updated_runtime["memory"] = {"scope": prior_scope, **updated_memory}
            proposed["runtime_config"] = updated_runtime
        proposed["runtime_config"] = _validate_runtime_config(
            proposed["runtime_config"], legacy_stored="runtime_config" not in values
        )
        for key, value in values.items():
            setattr(agent, key, value)
        agent.model_retry_policy = proposed["model_retry_policy"]
        agent.retrieval_config = proposed["retrieval_config"]
        agent.runtime_config = proposed["runtime_config"]
        await session.commit()
        # `updated_at` is filled in by the database on UPDATE, so the flush
        # expires it no matter what `expire_on_commit` says.  Reload it here,
        # inside the async context, rather than letting the response serializer
        # touch an expired attribute where no greenlet is available.
        await session.refresh(agent)
        return agent

    async def publish(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
    ) -> PublishedAgentVersion:
        self._require_permission(context, "agent_edit")
        workspace_id = _workspace_id(context)
        agent = await self._load_agent(session, context, agent_id, for_update=True)
        if agent is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)
        resolved_spec, resolved_spec_hash = await self._resolve_draft_spec(session, context, agent)
        version_number = (
            await session.scalar(
                select(func.max(AgentVersion.version_number)).where(
                    AgentVersion.agent_id == agent.id,
                    AgentVersion.workspace_id == workspace_id,
                )
            )
            or 0
        ) + 1
        version = AgentVersion(
            workspace_id=workspace_id,
            agent_id=agent.id,
            version_number=version_number,
            spec_schema_version=resolved_spec["spec_schema_version"],
            resolved_spec=resolved_spec,
            resolved_spec_hash=resolved_spec_hash,
            created_by=_principal_id(context),
        )
        session.add(version)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "AGENT_VERSION_CONFLICT", "The agent version could not be published.", 409
            ) from exc
        return PublishedAgentVersion(
            id=version.id,
            agent_id=version.agent_id,
            workspace_id=version.workspace_id,
            version_number=version.version_number,
            resolved_spec_hash=version.resolved_spec_hash,
            created_at=version.created_at,
        )

    async def preflight(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
    ) -> dict[str, Any]:
        self._require_permission(context, "agent_edit")
        agent = await self._load_agent(session, context, agent_id)
        if agent is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)
        resolved_spec, resolved_spec_hash = await self._resolve_draft_spec(session, context, agent)
        return {
            "status": "READY",
            "agent_id": agent.id,
            "workspace_id": agent.workspace_id,
            "draft_updated_at": agent.updated_at,
            "spec_schema_version": resolved_spec["spec_schema_version"],
            "resolved_spec_hash": resolved_spec_hash,
            "resolved_spec": resolved_spec,
        }

    async def derive_draft_values(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        version_id: UUID,
    ) -> dict[str, Any]:
        """Extract an editable-draft payload out of a published version.

        Derive does not silently overwrite the draft: it returns the values
        the caller reviews and then applies through the normal draft update
        path, where every field is validated again. Knowledge and tool
        bindings stay where they are managed (their own editors); only the
        draft-owned fields come back.
        """
        self._require_permission(context, "agent_edit")
        version = await self.get_version(session, context, agent_id, version_id)
        spec = version.resolved_spec or {}
        prompt = dict(spec.get("prompt") or {})
        model = dict(spec.get("model") or {})
        retrieval_source = dict(spec.get("retrieval") or {})
        retrieval = {
            key: value
            for key, value in retrieval_source.items()
            if key
            not in {
                "knowledge_binding_mode",
                "knowledge_snapshot_ids",
                "knowledge_snapshots",
                "knowledge_bindings",
            }
        }
        return {
            "source_version_id": str(version.id),
            "source_version_number": version.version_number,
            "source_resolved_spec_hash": version.resolved_spec_hash,
            "values": {
                "system_prompt": prompt.get("system_prompt"),
                "prompt_version": prompt.get("prompt_version"),
                "model_profile_id": model.get("profile_id"),
                "knowledge_binding_mode": retrieval_source.get("knowledge_binding_mode"),
                "model_retry_policy": model.get("retry_policy"),
                "retrieval_config": retrieval,
                "runtime_config": _draft_runtime_from_version(spec.get("runtime") or {}),
            },
        }

    async def _resolve_draft_spec(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent: Agent,
    ) -> tuple[dict[str, Any], str]:
        self._validate_draft_fields(
            name=agent.name,
            system_prompt=agent.system_prompt,
            prompt_version=agent.prompt_version,
            knowledge_binding_mode=agent.knowledge_binding_mode,
        )
        resolved_model = await self._resolve_model(session, context, agent)
        resolved_runtime = _resolved_runtime_config(
            agent.runtime_config, resolved_model, system_prompt=agent.system_prompt
        )
        if resolved_runtime.get("summary_policy") is not None:
            # The only evaluated candidate did not produce a usable summary.
            # Preserve the versioned contract for research and historical reads,
            # but do not publish a configuration that cannot meet its promise.
            raise AgentHubError(
                "SUMMARY_QUALITY_GATE_NOT_MET",
                "Automatic thread summaries are not available for publication.",
                422,
            )
        _validate_published_context_budget(resolved_runtime, resolved_model)
        bindings = await self._resolve_knowledge(session, context, agent)
        wiki_binding = await self._resolve_wiki_binding(session, context, agent)
        tools = await self._resolve_tools(
            session,
            context,
            agent,
            wiki_bound=wiki_binding is not None,
        )
        resolved_spec = _resolved_spec(
            agent=agent,
            settings=self.settings,
            model=resolved_model,
            bindings=bindings,
            tools=tools,
            wiki_binding=wiki_binding,
            resolved_runtime=resolved_runtime,
        )
        delegation = resolved_runtime.get("subagents") or resolved_runtime.get(
            "research_subagents", {}
        )
        worker_id = delegation.get("worker_model_profile_id")
        if worker_id:
            worker = await self._resolve_model(session, context, agent, profile_id=UUID(worker_id))
            worker_runtime = _resolve_runtime_limits(agent.runtime_config, worker)
            _validate_published_context_budget(worker_runtime, worker)
            resolved_spec["worker_model"] = _model_snapshot(
                worker, {"max_attempts": 1}, adaptive="context_policy" in worker_runtime
            )
            if "context_policy" in worker_runtime:
                resolved_spec["worker_context_policy"] = worker_runtime["context_policy"]
            if "allocation_profile" in worker_runtime:
                resolved_spec["worker_context_budget"] = worker_runtime["context_budget"]
        extractor_id = resolved_runtime.get("memory", {}).get("extractor_model_profile_id")
        if extractor_id:
            extractor = await self._resolve_model(
                session, context, agent, profile_id=UUID(extractor_id), extraction=True
            )
            extraction_runtime = _resolve_runtime_limits(agent.runtime_config, extractor)
            _validate_published_context_budget(extraction_runtime, extractor)
            adaptive = "context_policy" in extraction_runtime
            if not adaptive:
                try:
                    fixed_input_limit(
                        extractor[0], extraction_runtime["context_budget"]["reserved_output_tokens"]
                    )
                except ValueError:
                    raise AgentHubError(
                        "INVALID_AGENT_CONFIG", "No extractor input window.", 422
                    ) from None
            resolved_spec["memory_extractor"] = {
                "version": MEMORY_EXTRACTOR_VERSION,
                "model": _model_snapshot(extractor, {"max_attempts": 1}, adaptive=adaptive),
                "context_budget": extraction_runtime["context_budget"],
                **({"context_policy": extraction_runtime["context_policy"]} if adaptive else {}),
            }
        return resolved_spec, canonical_json_hash(resolved_spec)

    async def list_versions(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> list[AgentVersion]:
        await self.get_draft(session, context, agent_id)
        workspace_id = _workspace_id(context)
        result = await session.scalars(
            select(AgentVersion)
            .where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.agent_id == agent_id,
            )
            .order_by(AgentVersion.version_number)
        )
        return list(result)

    async def get_version(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        version_id: UUID,
    ) -> AgentVersion:
        self._require_permission(context, "workspace_read")
        workspace_id = _workspace_id(context)
        version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.id == version_id,
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.agent_id == agent_id,
            )
        )
        if version is None:
            raise AgentHubError("AGENT_VERSION_NOT_FOUND", "The agent version was not found.", 404)
        return version

    async def _resolve_model(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent: Agent,
        *,
        profile_id: UUID | None = None,
        extraction: bool = False,
    ) -> _PublicationModelResolution:
        repository = SqlAlchemyModelGatewayRepository(session)
        resolver = ModelProfileResolver(repository)
        has_tools = False
        if not extraction:
            bindings = await session.scalars(
                select(AgentTool).where(
                    AgentTool.workspace_id == agent.workspace_id,
                    AgentTool.agent_id == agent.id,
                )
            )
            has_tools = bool(
                list(bindings)
                or profile_id
                or agent.runtime_config.get("working_state_enabled")
                or (agent.runtime_config.get("tool_output_offload") or {}).get("enabled")
            )
        required = CapabilityRequirements(
            required=frozenset({"tool_calling"} if has_tools else set())
        )
        try:
            chain = await resolver.resolve_chain(
                context,
                profile_id or agent.model_profile_id,
                required_capabilities=required,
            )
        except ModelGatewayError as exc:
            if exc.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH:
                raise AgentHubError(
                    "MODEL_CAPABILITY_MISMATCH",
                    "The selected model chain lacks a required capability.",
                    422,
                ) from None
            raise _model_profile_unavailable() from None
        providers: dict[UUID, str] = {}
        provider_egress: dict[UUID, ProviderEgress] = {}
        for profile in chain:
            credential = await repository.get_provider_credential(
                context, profile.provider_credential_id
            )
            if credential is None or not credential.enabled:
                raise _model_profile_unavailable()
            providers[profile.id] = credential.provider
            try:
                normalized_base_url = normalize_provider_base_url(credential.base_url)
            except ProviderEgressError:
                raise _model_profile_unavailable() from None
            # A v1 ``None`` is an explicit provider-scoped default choice.
            # The transport resolves it from policy-owned builtins, never from
            # SDK state or environment variables.
            provider_egress[profile.id] = ProviderEgress(
                policy_version=PROVIDER_EGRESS_POLICY_VERSION,
                base_url=normalized_base_url,
            )
        if agent.runtime_config.get("context_policy") is not None:
            try:
                catalog = (
                    load_local_context_catalog(self.settings.model_context_catalog_path)
                    if self.settings.model_context_catalog_path is not None
                    else None
                )
                constrained = []
                for profile in chain:
                    metadata = profile.capabilities.context_metadata
                    if metadata is None:
                        constrained.append(profile)
                        continue
                    # Source records and catalog references are generated by the
                    # server, not evidence supplied by an editable profile.
                    metadata = replace(metadata, catalog_ref=None, source_records=None)
                    entry = (
                        catalog.resolve(
                            provider=providers[profile.id],
                            model=profile.model,
                            deployment_id=metadata.deployment_id,
                        )
                        if catalog is not None
                        else None
                    )
                    metadata, total_context, _source = apply_local_context_catalog(
                        provider=providers[profile.id],
                        model=profile.model,
                        deployment_id=metadata.deployment_id,
                        catalog=catalog,
                        declared_metadata=metadata,
                        declared_max_context_tokens=profile.capabilities.max_context_tokens,
                    )
                    if total_context is None and (
                        entry is None
                        or entry.metadata.input_output_semantics
                        is not InputOutputSemantics.INDEPENDENT_INPUT_OUTPUT
                        or entry.metadata.max_input_tokens is None
                    ):
                        raise ValueError("input-only capacity needs an exact trusted catalog entry")
                    constrained.append(
                        replace(
                            profile,
                            capabilities=replace(
                                profile.capabilities,
                                context_metadata=metadata,
                                max_context_tokens=total_context,
                            ),
                        )
                    )
                chain = tuple(constrained)
            except (TypeError, ValueError):
                raise AgentHubError(
                    "INVALID_CONTEXT_POLICY",
                    "Model capability sources are invalid or insufficient for this policy.",
                    422,
                ) from None
        return chain, providers, provider_egress

    async def _resolve_knowledge(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent: Agent,
    ) -> tuple[dict[str, Any], ...]:
        bindings = await self._load_knowledge_bindings(session, agent)
        service = KnowledgeSnapshotService()
        resolved: list[dict[str, Any]] = []
        for binding in bindings:
            if binding.binding_mode == "LATEST":
                resolved.append(
                    {
                        "knowledge_base_id": str(binding.knowledge_base_id),
                        "binding_mode": "LATEST",
                    }
                )
                continue
            if binding.snapshot_id is None:
                raise AgentHubError(
                    "INVALID_KNOWLEDGE_BINDING", "Pinned knowledge requires a snapshot.", 422
                )
            snapshot = await service.resolve_snapshot(
                session,
                context,
                binding.knowledge_base_id,
                binding.snapshot_id,
            )
            resolved.append(
                {
                    "knowledge_base_id": str(binding.knowledge_base_id),
                    "binding_mode": "PINNED",
                    "snapshot_id": str(snapshot.snapshot_id),
                    "snapshot_hash": snapshot.content_hash,
                }
            )
        return tuple(resolved)

    @staticmethod
    async def _load_knowledge_bindings(
        session: AsyncSession, agent: Agent
    ) -> list[AgentKnowledgeBinding]:
        result = await session.scalars(
            select(AgentKnowledgeBinding)
            .where(
                AgentKnowledgeBinding.workspace_id == agent.workspace_id,
                AgentKnowledgeBinding.agent_id == agent.id,
            )
            .order_by(AgentKnowledgeBinding.knowledge_base_id)
        )
        return list(result)

    async def _resolve_wiki_binding(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent: Agent,
    ) -> dict[str, Any] | None:
        """Resolve the draft Wiki binding once, at publish time.

        ``LATEST`` is resolved here and its result frozen into the spec: a
        published version is read forever after, so the binding it names must
        not move underneath historical runs or experiments. A publication
        whose sources include a revoked revision cannot be bound at all.
        """

        binding = await session.scalar(
            select(AgentWikiBinding).where(
                AgentWikiBinding.workspace_id == agent.workspace_id,
                AgentWikiBinding.agent_id == agent.id,
            )
        )
        if binding is None:
            return None
        wiki_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        if binding.binding_mode == "LATEST":
            compilation = await self._latest_publishable_wiki(
                session, wiki_context, agent.workspace_id, binding.knowledge_base_id
            )
            if compilation is None:
                raise AgentHubError(
                    "WIKI_BINDING_UNRESOLVED",
                    "No publishable Wiki publication exists for the bound knowledge base.",
                    422,
                )
        else:
            if binding.wiki_publication_id is None or binding.publication_hash is None:
                raise AgentHubError("INVALID_WIKI_BINDING", "The Wiki binding is invalid.", 422)
            compilation = await session.scalar(
                select(WikiCompilation).where(
                    WikiCompilation.workspace_id == agent.workspace_id,
                    WikiCompilation.knowledge_base_id == binding.knowledge_base_id,
                    WikiCompilation.id == binding.wiki_publication_id,
                )
            )
            if (
                compilation is None
                or compilation.status != "PUBLISHED"
                or compilation.content_hash != binding.publication_hash
            ):
                raise AgentHubError(
                    "WIKI_BINDING_INVALID",
                    "The bound Wiki publication does not match its frozen hash.",
                    422,
                )
        await WikiService().sources(
            session, wiki_context, compilation, require_current=False, share_lock=True
        )
        return {
            "schema_version": 1,
            "binding_mode": binding.binding_mode,
            "knowledge_base_id": str(binding.knowledge_base_id),
            "wiki_publication_id": str(compilation.id),
            "publication_hash": str(compilation.content_hash),
        }

    @staticmethod
    async def _latest_publishable_wiki(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        workspace_id: UUID,
        knowledge_base_id: UUID,
    ) -> WikiCompilation | None:
        """The newest published compilation whose sources are not revoked.

        Revoked publications are skipped rather than fatal: a LATEST binding
        names "the current Wiki", and a tombstoned one is no longer it.
        """

        service = WikiService()
        cursor: tuple[Any, UUID] | None = None
        while True:
            statement = select(WikiCompilation).where(
                WikiCompilation.workspace_id == workspace_id,
                WikiCompilation.knowledge_base_id == knowledge_base_id,
                WikiCompilation.status == "PUBLISHED",
            )
            if cursor is not None:
                published_at, publication_id = cursor
                statement = statement.where(
                    (WikiCompilation.published_at < published_at)
                    | (
                        (WikiCompilation.published_at == published_at)
                        & (WikiCompilation.id > publication_id)
                    )
                )
            candidates = list(
                await session.scalars(
                    statement.order_by(
                        WikiCompilation.published_at.desc(),
                        WikiCompilation.id,
                    ).limit(_WIKI_LATEST_SCAN_BATCH)
                )
            )
            if not candidates:
                break
            for compilation in candidates:
                try:
                    await service.sources(
                        session,
                        context,
                        compilation,
                        require_current=False,
                    )
                except AgentHubError as error:
                    if error.code == "WIKI_SOURCE_REVOKED":
                        continue
                    raise
                return compilation
            last = candidates[-1]
            cursor = (last.published_at, last.id)
        return None

    async def _resolve_tools(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent: Agent,
        *,
        wiki_bound: bool,
    ) -> tuple[dict[str, Any], ...]:
        bindings = await session.scalars(
            select(AgentTool)
            .where(AgentTool.workspace_id == agent.workspace_id, AgentTool.agent_id == agent.id)
            .order_by(AgentTool.tool_id)
        )
        projections: list[dict[str, Any]] = []
        seen_identities: set[str] = set()
        delegated_reads: set[str] = set()
        for binding in bindings:
            tool = await session.scalar(
                select(Tool).where(
                    Tool.id == binding.tool_id,
                    Tool.workspace_id == agent.workspace_id,
                )
            )
            if tool is None or not tool.enabled:
                raise AgentHubError("TOOL_NOT_FOUND", "The tool was not found.", 404)
            statement = select(ToolRevision).where(
                ToolRevision.workspace_id == agent.workspace_id,
                ToolRevision.tool_id == binding.tool_id,
            )
            if binding.tool_revision_id is not None:
                statement = statement.where(ToolRevision.id == binding.tool_revision_id)
            else:
                statement = statement.order_by(desc(ToolRevision.revision_number)).limit(1)
            revision = await session.scalar(statement)
            if revision is None:
                raise AgentHubError(
                    "TOOL_REVISION_NOT_FOUND", "The tool revision was not found.", 404
                )
            safe_spec = validate_tool_spec(revision.spec)
            if canonical_json_hash(safe_spec) != revision.spec_hash:
                raise AgentHubError("TOOL_REVISION_INVALID", "The tool revision is invalid.", 422)
            executable_spec = validate_executable_tool_spec(safe_spec)
            identity = executable_spec["identity"]
            # Tool projections retain only revision references, so check the
            # validated identity here before freezing the draft.
            if (
                identity in {READ_ARTIFACT, READ_TOOL_ARTIFACT}
                and agent.runtime_config.get("tool_output_offload", {}).get("enabled") is True
            ):
                raise AgentHubError(
                    "DUPLICATE_TOOL_IDENTITY",
                    "The tool identity is reserved for artifact readback.",
                    422,
                )
            if identity == "delegate_research_subtasks":
                raise AgentHubError(
                    "DUPLICATE_TOOL_IDENTITY",
                    "The tool identity is reserved for research delegation.",
                    422,
                )
            if (
                identity == "plan_task"
                and agent.runtime_config.get("working_state_enabled") is True
            ):
                raise AgentHubError(
                    "DUPLICATE_TOOL_IDENTITY", "The tool identity is reserved for planning.", 422
                )
            if identity == "query_wiki" and not wiki_bound:
                raise AgentHubError(
                    "WIKI_BINDING_REQUIRED",
                    "The query_wiki tool requires a published Wiki binding.",
                    422,
                )
            if identity in seen_identities:
                # The model proposes a call by identity and the runtime
                # dispatches by identity, so two bound tools answering to the
                # same name have no defined winner. Refusing at publish is the
                # only place that ambiguity can still be corrected by a human;
                # after this it would be decided by row order.
                raise AgentHubError(
                    "DUPLICATE_TOOL_IDENTITY",
                    "Two bound tools share the same identity.",
                    422,
                )
            if (
                executable_spec["effect"] == "READ"
                and executable_spec["approval_policy"] == "NEVER"
                and executable_spec["risk_level"] in {"LOW", "MEDIUM"}
            ):
                delegated_reads.add(identity)
            if identity == "search_tools" and agent.runtime_config.get("deferred_tool_threshold"):
                raise AgentHubError("DUPLICATE_TOOL_IDENTITY", "Tool search name conflict.", 422)
            seen_identities.add(identity)
            projection = {
                "tool_revision_id": str(revision.id),
                "tool_spec_hash": revision.spec_hash,
                "effect": executable_spec["effect"],
                "risk_level": executable_spec["risk_level"],
                "approval_policy": executable_spec["approval_policy"],
            }
            if executable_spec["kind"] == "mcp":
                # Only remote tools carry this. Builtin projections are left
                # byte-identical to what every already-published version froze.
                projection["source_kind"] = "mcp"
                await self._validate_mcp_connection(
                    session, agent.workspace_id, executable_spec["mcp"]["connection_id"]
                )
            projections.append(projection)
        for template in agent.runtime_config.get("subagents", {}).get("templates", []):
            if not set(template["allowed_tools"]) <= delegated_reads:
                raise AgentHubError(
                    "INVALID_AGENT_CONFIG", "Worker tools require authorized automatic reads.", 422
                )
        return tuple(projections)

    @staticmethod
    async def _validate_mcp_connection(
        session: AsyncSession, workspace_id: UUID, connection_id: str
    ) -> None:
        """Refuse to publish a remote tool that could not be called today.

        Publishing is a promise that the frozen version is runnable. A tool
        pointing at a connection that has been deleted, belongs to another
        workspace, or has been deliberately switched off is not, and finding
        that out at publish time is much cheaper than finding it out mid-run.
        """

        record = await session.execute(
            select(McpConnection.enabled).where(
                McpConnection.id == UUID(connection_id),
                McpConnection.workspace_id == workspace_id,
            )
        )
        row = record.first()
        if row is None:
            raise AgentHubError(
                "MCP_CONNECTION_NOT_FOUND", "The MCP connection was not found.", 404
            )
        if not row.enabled:
            raise AgentHubError("MCP_CONNECTION_DISABLED", "The MCP connection is disabled.", 409)

    @staticmethod
    async def _load_agent(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        *,
        for_update: bool = False,
    ) -> Agent | None:
        statement = select(Agent).where(
            Agent.id == agent_id,
            Agent.workspace_id == _workspace_id(context),
        )
        if for_update:
            statement = statement.with_for_update()
        return await session.scalar(statement)

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _validate_draft_fields(
        *, name: str, system_prompt: str, prompt_version: int, knowledge_binding_mode: str
    ) -> None:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise AgentHubError("INVALID_AGENT", "The agent draft is invalid.", 422)
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise AgentHubError("INVALID_AGENT", "The agent draft is invalid.", 422)
        if (
            isinstance(prompt_version, bool)
            or not isinstance(prompt_version, int)
            or prompt_version < 1
        ):
            raise AgentHubError("INVALID_AGENT", "The agent draft is invalid.", 422)
        if knowledge_binding_mode not in {"PINNED", "LATEST"}:
            raise AgentHubError(
                "INVALID_KNOWLEDGE_BINDING",
                "The knowledge binding mode is invalid.",
                422,
            )


def _model_snapshot(model, retry_policy, *, adaptive):
    chain, providers, provider_egress = _publication_model_parts(model)
    primary = chain[0]
    primary_projection = _profile_projection(
        primary,
        providers[primary.id],
        include_context_metadata=adaptive,
        provider_egress=_provider_egress_for(primary.id, provider_egress),
    )
    primary_projection.update(
        {
            "profile_id": str(primary.id),
            "credential_ref": str(primary.provider_credential_id),
            "retry_policy": retry_policy,
            "fallback_chain": [str(profile.id) for profile in chain[1:]],
            "fallback_profiles": [
                {
                    **_profile_projection(
                        profile,
                        providers[profile.id],
                        include_context_metadata=adaptive,
                        provider_egress=_provider_egress_for(profile.id, provider_egress),
                    ),
                    "profile_id": str(profile.id),
                    "credential_ref": str(profile.provider_credential_id),
                }
                for profile in chain[1:]
            ],
        }
    )
    return primary_projection


def _resolved_spec(
    *,
    agent: Agent,
    settings: Settings | None = None,
    model: _PublicationModel | _PublicationModelResolution,
    bindings: tuple[dict[str, Any], ...] | None = None,
    snapshots: tuple[ResolvedKnowledgeSnapshot, ...] | None = None,
    tools: tuple[dict[str, Any], ...],
    wiki_binding: dict[str, Any] | None = None,
    resolved_runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    runtime = (
        _resolved_runtime_config(agent.runtime_config, model, system_prompt=agent.system_prompt)
        if resolved_runtime is None
        else dict(resolved_runtime)
    )
    adaptive = "context_policy" in runtime
    summary = runtime.get("summary_policy")
    retry_policy = _validate_retry_policy(agent.model_retry_policy)
    primary_projection = _model_snapshot(model, retry_policy, adaptive=adaptive)
    if bindings is None:
        bindings = tuple(
            {
                "knowledge_base_id": str(snapshot.knowledge_base_id),
                "binding_mode": "PINNED",
                "snapshot_id": str(snapshot.snapshot_id),
                "snapshot_hash": snapshot.content_hash,
            }
            for snapshot in (snapshots or ())
        )
    snapshot_refs = [
        {
            "snapshot_id": item["snapshot_id"],
            "snapshot_hash": item["snapshot_hash"],
        }
        for item in bindings
        if item["binding_mode"] == "PINNED"
    ]
    retrieval = _validate_retrieval_config(agent.retrieval_config, settings=settings)
    if not bindings and wiki_binding is None:
        # No index is reachable. Preserve the non-retrieval spec shape used
        # by strict case-budget admission and avoid irrelevant hash changes.
        for key in SPARSE_FIELDS:
            retrieval.pop(key, None)
    retrieval.update(
        {
            "knowledge_binding_mode": agent.knowledge_binding_mode,
            "knowledge_snapshot_ids": [item["snapshot_id"] for item in snapshot_refs],
            "knowledge_snapshots": snapshot_refs,
            "knowledge_bindings": list(bindings),
        }
    )
    spec: dict[str, Any] = {
        "spec_schema_version": (
            SUMMARY_SPEC_SCHEMA_VERSION
            if summary is not None
            else HISTORY_SPEC_SCHEMA_VERSION
            if runtime.get("history_policy") is not None
            else ADAPTIVE_SPEC_SCHEMA_VERSION
            if adaptive
            else SPEC_SCHEMA_VERSION
        ),
        "model": primary_projection,
        "prompt": {
            "system_prompt": agent.system_prompt,
            "prompt_version": agent.prompt_version,
        },
        "retrieval": retrieval,
        "tools": list(tools),
        "runtime": runtime,
    }
    # Absent means "never bound": every version published before Wiki binding
    # existed, and every agent without one, keeps its exact previous bytes.
    if wiki_binding is not None:
        spec["wiki_binding"] = wiki_binding
    return spec


def _profile_projection(
    profile: ResolvedModelProfile,
    provider: str,
    *,
    include_context_metadata: bool = False,
    provider_egress: ProviderEgress | None = None,
) -> dict[str, Any]:
    result = {
        "provider": provider,
        "model": profile.model,
        "temperature": _canonical_float(profile.temperature),
        "max_tokens": profile.max_tokens,
        "timeout_seconds": _canonical_float(profile.timeout_seconds),
        "capabilities": {
            "tool_calling": profile.capabilities.tool_calling,
            "streaming": profile.capabilities.streaming,
            "structured_output": profile.capabilities.structured_output,
            "vision": profile.capabilities.vision,
            "max_context_tokens": profile.capabilities.max_context_tokens,
        },
    }
    context_metadata = getattr(profile.capabilities, "context_metadata", None)
    if getattr(profile.capabilities, "aliyun_deepseek_non_thinking", False) is True:
        result["capabilities"]["aliyun_deepseek_non_thinking"] = True
    if include_context_metadata and context_metadata is not None:
        result["capabilities"]["context_metadata"] = context_metadata_to_mapping(context_metadata)
    if provider_egress is not None:
        result["provider_egress"] = {
            "policy_version": provider_egress.policy_version,
            "base_url": provider_egress.base_url,
        }
    return result


def _publication_model_parts(
    model: _PublicationModel | _PublicationModelResolution,
) -> tuple[
    tuple[ResolvedModelProfile, ...],
    dict[UUID, str],
    dict[UUID, ProviderEgress] | None,
]:
    provider_egress = model[2] if len(model) == 3 else None
    return model[0], model[1], provider_egress


def _provider_egress_for(
    profile_id: UUID,
    bindings: dict[UUID, ProviderEgress] | None,
) -> ProviderEgress | None:
    if bindings is None:
        return None
    try:
        return bindings[profile_id]
    except KeyError:
        raise _model_profile_unavailable() from None


def _canonical_float(value: Any) -> float:
    numeric = float(value)
    return 0.0 if numeric == 0 else numeric


def _validate_retry_policy(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retry policy is invalid.", 422)
    allowed = {"max_attempts"}
    if not set(value).issubset(allowed):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retry policy is invalid.", 422)
    attempts = value.get("max_attempts", 1)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 5:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retry policy is invalid.", 422)
    return {"max_attempts": attempts}


def _validate_retrieval_config(
    value: Mapping[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value).issubset(_RETRIEVAL_KEYS):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    explicitly_none = {key for key, item in value.items() if item is None}
    result = {**DEFAULT_RETRIEVAL_CONFIG, **dict(value)}
    active_settings = settings or get_settings()
    sparse = SparseProfile.from_settings(active_settings).projection()
    for key in SPARSE_FIELDS:
        requested = value.get(key)
        if requested is not None and (isinstance(requested, bool) or requested != sparse.get(key)):
            raise AgentHubError(
                "INVALID_AGENT_CONFIG",
                f"{key} is not supported by the deployed sparse encoder.",
                422,
            )
        result.pop(key, None)
    result.update(sparse)
    for key, configured in (
        ("embedding_model", active_settings.knowledge_embedding_model),
        ("reranker_model", active_settings.knowledge_reranker_model),
    ):
        requested = value.get(key)
        if requested is not None and requested != configured:
            raise AgentHubError(
                "INVALID_AGENT_CONFIG",
                f"{key} is not supported by the deployed retrieval components.",
                422,
            )
        result[key] = configured
    if result["retrieval_strategy"] not in {item.value for item in RetrievalStrategy}:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    for key in ("dense_top_k", "sparse_top_k", "candidate_top_k", "final_top_k"):
        item = result[key]
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    for key in _RETRIEVAL_OPTIONAL_KEYS:
        item = value.get(key)
        upper = 64_000 if key == "context_budget_bytes" else 100
        lower = 2 if key == "context_budget_bytes" else 1
        if item is not None and (
            isinstance(item, bool) or not isinstance(item, int) or not lower <= item <= upper
        ):
            raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    projection = result.get("evidence_projection")
    if projection is not None and (
        projection != "compact_v1" or result.get("context_budget_bytes") is None
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    if projection is None:
        result.pop("evidence_projection", None)
    if result.get("paper_answer_policy") is None:
        result.pop("paper_answer_policy", None)
    elif (
        result["paper_answer_policy"]
        not in ("verified_quotes_v1", "sentence_ids_v1", "sentence_ids_v2")
        or projection != "compact_v1"
    ):
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "The paper answer policy requires compact evidence.", 422
        )
    if result.get("query_rewrite") is None:
        result.pop("query_rewrite", None)
    elif result["query_rewrite"] not in QUERY_REWRITES:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The query rewrite is invalid.", 422)
    method = result.get("rerank_method")
    if method is None:
        result.pop("rerank_method", None)
    elif (
        method != "sentence_evidence_v1"
        or result["retrieval_strategy"] != RetrievalStrategy.HYBRID_RERANK.value
        or result.get("evidence_set_selector") is not None
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The reranking method is invalid.", 422)
    selector = result.get("evidence_set_selector")
    if selector is not None and (
        selector not in EVIDENCE_SELECTORS
        or (
            selector in ("tier3_adaptive", "per_hop_rerank")
            and result["retrieval_strategy"] != RetrievalStrategy.HYBRID_RERANK.value
        )
        or result.get("context_budget_bytes") is None
        or projection is not None
        or result["final_top_k"] > 10
        or result["candidate_top_k"] > 20
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    if selector is None:
        result.pop("evidence_set_selector", None)
    if selector in ("adaptive_complementary", "per_hop_rerank") and (
        result["retrieval_strategy"] != RetrievalStrategy.HYBRID_RERANK.value
        or (selector == "adaptive_complementary" and result["candidate_top_k"] < 12)
    ):
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "The multi-hop retrieval config is invalid.", 422
        )
    use_selector = result.get("per_hop_complementary")
    if use_selector is None:
        result.pop("per_hop_complementary", None)
    elif selector != "per_hop_rerank" or type(use_selector) is not bool:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The per-hop selector option is invalid.", 422)
    if result["final_top_k"] > result["candidate_top_k"]:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    if result.get("rerank_top_k") is not None and (
        result["rerank_top_k"] > result["candidate_top_k"]
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The retrieval config is invalid.", 422)
    if "context_budget_bytes" in explicitly_none:
        result.pop("context_budget_bytes", None)
    return result


def _draft_runtime_from_version(value: Mapping[str, Any]) -> dict[str, Any]:
    """Derive editable intent, not client-supplied frozen budget evidence."""
    result = dict(value)
    policy = value.get("context_policy")
    if isinstance(policy, Mapping):
        editable = {
            key: policy[key]
            for key in (
                "policy_version",
                "preset",
                "workspace_input_limit",
                "workspace_input_limit_source",
                "soft_trigger_percent",
                "hard_trigger_percent",
                "target_percent",
                "counter_id",
                "retained_recent_turns",
                "max_history_groups",
                "safety_reserve_percent",
                "safety_reserve_tokens",
            )
            if key in policy
        }
        if editable.get("workspace_input_limit_source") in {"UNSET", "DEFAULT"}:
            editable.pop("workspace_input_limit", None)
        result["context_policy"] = editable
    memory = value.get("memory")
    if isinstance(memory, Mapping):
        result["memory"] = dict(memory)
        if memory.get("max_memory_tokens_source") in {"UNSET", "DEFAULT"}:
            result["memory"].pop("max_memory_tokens", None)
    summary_policy = value.get("summary_policy")
    if isinstance(summary_policy, Mapping):
        result["summary_policy"] = dict(summary_policy)
    return result


def _normalize_summary_policy_request(value: Any) -> dict[str, Any]:
    """Validate the strict M4 opt-in contract without resolving model data."""

    if not isinstance(value, Mapping) or not set(value).issubset(_SUMMARY_POLICY_KEYS):
        raise AgentHubError("INVALID_SUMMARY_POLICY", "The summary policy is invalid.", 422)
    if value.get("enabled") is not True:
        raise AgentHubError(
            "INVALID_SUMMARY_POLICY", "The summary policy must be explicitly enabled.", 422
        )
    fixed_values = {
        "policy_version": SUMMARY_POLICY_VERSION,
        "prompt_version": SUMMARY_PROMPT_VERSION,
        "validator_version": SUMMARY_VALIDATOR_VERSION,
        "tokenizer_id": "approx_language_v1",
        "tokenizer_version": SUMMARY_TOKENIZER_VERSION,
        **SUMMARY_THRESHOLD_PERCENTS,
    }
    for key, expected in fixed_values.items():
        actual = value.get(key, expected)
        if (
            isinstance(actual, bool)
            and not isinstance(expected, bool)
            or type(actual) is not type(expected)
            or actual != expected
        ):
            raise AgentHubError(
                "INVALID_SUMMARY_POLICY",
                f"The summary policy field {key} is unsupported or invalid.",
                422,
            )
    return {
        "enabled": True,
        "policy_version": SUMMARY_POLICY_VERSION,
        "prompt_version": SUMMARY_PROMPT_VERSION,
        "validator_version": SUMMARY_VALIDATOR_VERSION,
        "tokenizer_id": "approx_language_v1",
        "tokenizer_version": SUMMARY_TOKENIZER_VERSION,
        **SUMMARY_THRESHOLD_PERCENTS,
    }


def _validate_runtime_config(
    value: Mapping[str, Any], *, legacy_stored: bool = False
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value).issubset(_RUNTIME_KEYS):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    result = {**DEFAULT_RUNTIME_CONFIG, **dict(value)}
    result.pop("allocation_profile", None)
    result.pop("tool_output_offload", None)
    result.pop("token_calibration_enabled", None)
    result.pop("working_state_enabled", None)
    result.pop("subagents", None)
    result.pop("research_subagents", None)
    try:
        result.update(normalize_runtime_opt_ins(value))
    except ValueError:
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422) from None
    context_budget = result.get("context_budget")
    if not isinstance(context_budget, Mapping) or not set(context_budget).issubset(
        _CONTEXT_BUDGET_KEYS
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    result["context_budget"] = {
        **DEFAULT_RUNTIME_CONFIG["context_budget"],
        **dict(context_budget),
    }
    raw_sources = value.get("context_budget_sources")
    if raw_sources is None:
        raw_sources = {}
    if (
        not isinstance(raw_sources, Mapping)
        or not set(raw_sources).issubset(_CONTEXT_BUDGET_KEYS)
        or any(
            not isinstance(source, str) or source not in _CONFIGURATION_SOURCES
            for source in raw_sources.values()
        )
    ):
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "The budget configuration sources are invalid.", 422
        )
    supplied_budget = value.get("context_budget", {})
    legacy_default_budget = (
        legacy_stored
        and value.get("context_budget_sources") is None
        and result["context_budget"] == DEFAULT_CONTEXT_BUDGET
    )
    sources = {}
    for key in _CONTEXT_BUDGET_KEYS:
        source = raw_sources.get(
            key, "CUSTOM" if key in supplied_budget and not legacy_default_budget else "UNSET"
        )
        if source == "CUSTOM" and key not in supplied_budget:
            raise AgentHubError("INVALID_AGENT_CONFIG", "A custom budget needs a value.", 422)
        sources[key] = source
    for key in _RUNTIME_SCALAR_KEYS:
        item = result[key]
        if (
            isinstance(item, bool)
            or not isinstance(item, int)
            or not 1 <= item <= MAX_RUNTIME_LIMITS[key]
        ):
            raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    cost_limit = result["max_cost_micro_usd"]
    if cost_limit is not None and (
        isinstance(cost_limit, bool)
        or not isinstance(cost_limit, int)
        or not 1 <= cost_limit <= MAX_RUN_COST_LIMIT_MICRO_USD
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    for item in result["context_budget"].values():
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    for key, maximum in MAX_CONTEXT_BUDGET.items():
        if result["context_budget"][key] > maximum:
            raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    for key, source in sources.items():
        if source != "CUSTOM":
            result["context_budget"][key] = DEFAULT_CONTEXT_BUDGET[key]
    result["context_budget_sources"] = sources
    memory = result.get("memory")
    if not isinstance(memory, Mapping) or not set(memory).issubset(_MEMORY_KEYS):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    memory = {**DEFAULT_MEMORY_CONFIG, **dict(memory)}
    if any(
        not isinstance(item, bool) for key, item in memory.items() if key in DEFAULT_MEMORY_CONFIG
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    if "scope" in memory and (
        memory["scope"] not in ("USER", "AGENT") or not memory["long_term_memory"]
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The memory scope is invalid.", 422)
    if "extractor_model_profile_id" in memory:
        try:
            memory["extractor_model_profile_id"] = extractor_profile_id(
                memory["extractor_model_profile_id"], enabled=memory["long_term_memory"]
            )
        except ValueError:
            raise AgentHubError("INVALID_AGENT_CONFIG", "Invalid memory extractor.", 422) from None
    if "active_scope_tags" in memory:
        try:
            tags = active_memory_tags(
                memory.pop("active_scope_tags"), enabled=memory["long_term_memory"]
            )
        except ValueError as exc:
            raise AgentHubError("INVALID_AGENT_CONFIG", "Invalid memory scope tags.", 422) from exc
        if tags:
            memory["active_scope_tags"] = tags
    memory_tokens = memory.get("max_memory_tokens")
    if memory_tokens is not None and (
        isinstance(memory_tokens, bool) or not isinstance(memory_tokens, int) or memory_tokens < 1
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The runtime config is invalid.", 422)
    memory_source = memory.get("max_memory_tokens_source")
    if memory_source is None:
        memory_source = "CUSTOM" if memory_tokens is not None else "UNSET"
    if not isinstance(memory_source, str) or memory_source not in _CONFIGURATION_SOURCES:
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "The memory configuration source is invalid.", 422
        )
    if (memory_source == "CUSTOM") != (memory_tokens is not None):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The memory source and value conflict.", 422)
    if not memory["long_term_memory"] and memory_tokens is not None:
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "A memory budget requires long-term memory.", 422
        )
    selection_policy = memory.get("selection_policy")
    if selection_policy is not None and (
        not memory["long_term_memory"]
        or not isinstance(selection_policy, str)
        or selection_policy not in SUPPORTED_MEMORY_SELECTION_POLICIES
    ):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The memory selection policy is invalid.", 422)
    memory.pop("max_memory_tokens", None)
    memory.pop("max_memory_tokens_source", None)
    memory.pop("selection_policy", None)
    if memory["long_term_memory"]:
        memory["max_memory_tokens_source"] = memory_source
        if memory_tokens is not None:
            memory["max_memory_tokens"] = memory_tokens
        if selection_policy is not None:
            memory["selection_policy"] = selection_policy
    # All-false is the same decision as never having had the key, so it is
    # written the same way: absent. Projecting a block of falses would change
    # the canonical JSON of every republished draft and therefore its hash,
    # which is the same reason ``source_kind`` is added conditionally above.
    if any(memory[key] for key in DEFAULT_MEMORY_CONFIG):
        result["memory"] = memory
    else:
        result.pop("memory", None)
    policy_request = value.get("context_policy")
    if policy_request is None:
        result.pop("context_policy", None)
    else:
        try:
            result["context_policy"] = normalize_context_policy_request(policy_request)
        except (TypeError, ValueError):
            raise AgentHubError(
                "INVALID_CONTEXT_POLICY", "The context policy is invalid.", 422
            ) from None
    analysis_policy = value.get("analysis_answer_policy")
    if analysis_policy is None:
        result.pop("analysis_answer_policy", None)
    elif analysis_policy not in ("grounded_table_v1", "grounded_table_v2"):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The analysis answer policy is invalid.", 422)
    support_policy = value.get("support_answer_policy")
    if support_policy is None:
        result.pop("support_answer_policy", None)
    elif support_policy != "support_facts_v1":
        raise AgentHubError("INVALID_AGENT_CONFIG", "The support answer policy is invalid.", 422)
    history_policy = value.get("history_policy")
    if history_policy is None:
        result.pop("history_policy", None)
    elif history_policy != "deterministic_history_v1":
        raise AgentHubError(
            "INVALID_CONTEXT_POLICY", "The history policy requires an adaptive context policy.", 422
        )
    elif policy_request is None:
        if value.get("summary_policy") is not None:
            raise AgentHubError(
                "INVALID_SUMMARY_POLICY",
                "The summary policy requires adaptive context and deterministic history policies.",
                422,
            )
        raise AgentHubError(
            "INVALID_CONTEXT_POLICY", "The history policy requires an adaptive context policy.", 422
        )
    else:
        result["history_policy"] = history_policy
    summary_policy = value.get("summary_policy")
    if summary_policy is None:
        result.pop("summary_policy", None)
    elif policy_request is None or history_policy != "deterministic_history_v1":
        raise AgentHubError(
            "INVALID_SUMMARY_POLICY",
            "The summary policy requires adaptive context and deterministic history policies.",
            422,
        )
    else:
        result["summary_policy"] = _normalize_summary_policy_request(summary_policy)
    return result


# read_offloaded_slice charges the UTF-8 JSON page plus 128 envelope units.
# Leave 384 bytes for an unfiltered character page including the scoped ref,
# tool identity, counters and a complete UTF-8 scalar. Long filters and whole
# lines can still need larger budgets.
MIN_OFFLOAD_TOOL_TOKENS = 512


def _offload_mandatory_tokens(
    system_prompt: str, policy: Mapping[str, Any] | None, *, working_state: bool = False
) -> int:
    """Price the known prefix and built-ins without assuming a future user task."""
    from packages.agent_runtime.context_budget import ApproxTokenEstimator
    from packages.agent_runtime.runtime_projection import _RUNTIME_POLICY
    from packages.agent_runtime.working_state import working_state_definition

    tools = [read_tool_artifact_definition(identity=READ_ARTIFACT)]
    if working_state:
        tools.append(working_state_definition())
    estimate = ApproxTokenEstimator().estimate
    total = estimate(_RUNTIME_POLICY) + estimate(system_prompt)
    for tool in tools:
        schema = json.dumps(
            tool.input_schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        total += estimate(tool.identity) + estimate(tool.description) + estimate(schema)
    if policy and not policy["counter"]["includes_protocol_overhead"]:
        counter = policy["counter"]
        total += (
            counter["request_overhead_tokens"]
            + 2 * counter["message_overhead_tokens"]
            + len(tools) * counter["tool_overhead_tokens"]
        )
    return total


def _resolved_runtime_config(
    runtime_config: Mapping[str, Any],
    resolved_model: _PublicationModel | _PublicationModelResolution,
    *,
    system_prompt: str = "",
) -> dict[str, Any]:
    """Only the parent publishes read_artifact. Never revalidate historical snapshots."""
    runtime = _resolve_runtime_limits(runtime_config, resolved_model)
    if not runtime.get("tool_output_offload", {}).get("enabled"):
        return runtime
    budget = runtime["context_budget"]
    policy = runtime.get("context_policy")
    try:
        available = (
            policy["input_limit_tokens"]
            if policy is not None
            else fixed_input_limit(resolved_model[0], budget["reserved_output_tokens"])
        )
    except ValueError:
        raise AgentHubError(
            "INVALID_AGENT_CONFIG", "Tool offload requires a known effective input window.", 422
        ) from None
    caps = resolve_allocation(available, runtime.get("allocation_profile", "legacy"))
    mandatory = _offload_mandatory_tokens(
        system_prompt, policy, working_state=runtime.get("working_state_enabled") is True
    )
    effective = min(available - mandatory, budget["max_tool_result_tokens"])
    if caps is not None:
        if caps.mandatory < mandatory:
            raise AgentHubError(
                "INVALID_AGENT_CONFIG",
                "Tool offload requires the mandatory budget to fit the prompt and built-in tools.",
                422,
            )
        effective = min(effective, caps.tool)
    if effective < MIN_OFFLOAD_TOOL_TOKENS:
        raise AgentHubError(
            "INVALID_AGENT_CONFIG",
            f"Tool offload requires at least {MIN_OFFLOAD_TOOL_TOKENS} effective "
            "tool result tokens for read_artifact. Check max_tool_result_tokens, "
            "the allocation profile and the effective input window.",
            422,
        )
    return runtime


def _resolve_runtime_limits(
    runtime_config: Mapping[str, Any],
    resolved_model: _PublicationModel | _PublicationModelResolution,
) -> dict[str, Any]:
    """Resolve one new publication without reinterpreting numeric defaults.

    Sources are kept in the draft, so an explicit value equal to a historical
    default is still custom. Existing published specs never pass through here.
    """
    validated = _validate_runtime_config(runtime_config, legacy_stored=True)
    sources = validated["context_budget_sources"]
    profile_name = validated.get("allocation_profile", "legacy")
    policy_request = validated.get("context_policy")
    summary_policy = validated.get("summary_policy")
    if summary_policy is not None:
        validated["summary_policy"] = _normalize_summary_policy_request(summary_policy)
    if policy_request is not None:
        model_inputs = [
            {
                **_profile_projection(
                    profile, resolved_model[1][profile.id], include_context_metadata=True
                ),
                "profile_id": str(profile.id),
                "credential_ref": str(profile.provider_credential_id),
            }
            for profile in resolved_model[0]
        ]
        try:
            policy = resolve_context_policy(
                policy_request,
                model_inputs,
                reserved_output_tokens=validated["context_budget"]["reserved_output_tokens"],
            )
        except (TypeError, ValueError):
            raise AgentHubError(
                "INVALID_CONTEXT_POLICY", "The context policy cannot be resolved safely.", 422
            ) from None
        validated["context_policy"] = policy
        derived = derive_context_budget(policy["input_limit_tokens"])
        for key, value in derived.items():
            if sources[key] != "CUSTOM":
                validated["context_budget"][key] = value
        memory = validated.get("memory")
        if isinstance(memory, dict) and memory.get("long_term_memory"):
            if memory["max_memory_tokens_source"] != "CUSTOM":
                memory["max_memory_tokens"] = min(4096, policy["input_limit_tokens"])
        new_publish_budget(
            validated["context_budget"], sources, policy["input_limit_tokens"], profile_name, memory
        )
        return validated
    windows = [
        profile.capabilities.max_context_tokens
        for profile in resolved_model[0]
        if isinstance(profile.capabilities.max_context_tokens, int)
        and not isinstance(profile.capabilities.max_context_tokens, bool)
    ]
    if windows and not any(source == "CUSTOM" for source in sources.values()):
        validated["context_budget"] = derive_context_budget(min(windows))
    memory = validated.get("memory")
    if isinstance(memory, dict) and memory.get("long_term_memory"):
        if memory["max_memory_tokens_source"] != "CUSTOM":
            memory["max_memory_tokens"] = (
                derive_memory_tokens(min(windows)) if windows else DEFAULT_MEMORY_TOKENS
            )
    budget = validated["context_budget"]
    if profile_name != "legacy":
        try:
            input_limit = fixed_input_limit(resolved_model[0], budget["reserved_output_tokens"])
        except ValueError:
            raise AgentHubError("INVALID_AGENT_CONFIG", "No effective input window.", 422) from None
        new_publish_budget(budget, sources, input_limit, profile_name, memory)
        return validated
    if isinstance(memory, dict):
        memory.pop("max_memory_tokens_source", None)
    # Schema 1/2 consumers keep their original runtime shape and default hash.
    validated.pop("context_budget_sources", None)
    return validated


def _validate_published_context_budget(
    runtime_config: Mapping[str, Any],
    resolved_model: tuple[tuple[ResolvedModelProfile, ...], dict[UUID, str]],
) -> None:
    budget = runtime_config.get("context_budget")
    if not isinstance(budget, Mapping):
        raise AgentHubError("INVALID_AGENT_CONFIG", "The context budget is invalid.", 422)
    for profile in resolved_model[0]:
        max_context = profile.capabilities.max_context_tokens
        if not isinstance(max_context, int):
            continue
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value >= max_context
            for value in budget.values()
        ):
            raise AgentHubError(
                "INVALID_AGENT_CONFIG",
                "Each context budget must remain below the model context limit.",
                422,
            )


def _model_profile_unavailable() -> AgentHubError:
    return AgentHubError(
        "MODEL_PROFILE_DISABLED",
        "The model profile is unavailable.",
        422,
    )


def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.workspace_id)
    except ValueError:
        raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None


def _principal_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        if context.user_id is None:
            raise ValueError
        return UUID(context.user_id)
    except ValueError:
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from None


__all__ = [
    "AgentPublishService",
    "DEFAULT_RETRIEVAL_CONFIG",
    "DEFAULT_RUNTIME_CONFIG",
    "PublishedAgentVersion",
    "SPEC_SCHEMA_VERSION",
]
