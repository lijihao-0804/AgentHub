"""M4-B published-version-bound READ tool execution runtime."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from threading import RLock
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.models import AgentVersion, ToolRevision
from packages.control_plane.audit import assert_safe_metadata
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import execution_deadline, remaining_call_seconds
from packages.core.execution_context.dispatch import check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.observability import NoopTraceSink
from packages.observability.contracts import TraceSink, TraceSpan
from packages.observability.timing import timed_span
from packages.tools.audit import NoopToolAuditSink, ToolAudit, ToolAuditSink, record_tool_audit
from packages.tools.contracts import (
    SelectorBinding,
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolResult,
    ToolResultStatus,
    ToolRisk,
    ToolSourceKind,
)
from packages.tools.error_hints import format_validation_hint
from packages.tools.errors import ToolHandlerError
from packages.tools.policy import ToolPolicy, ToolPolicyDecision
from packages.tools.projections import evidence_refs
from packages.tools.registry import ToolHandler, ToolRegistry
from packages.tools.validation import (
    validate_executable_tool_spec as _validate_executable_tool_spec,
)

logger = logging.getLogger(__name__)

_PUBLISHED_TOOL_CACHE_SIZE = 128
_published_tool_cache: OrderedDict[tuple[UUID, UUID, str], tuple[ToolDefinition, ...]] = (
    OrderedDict()
)
_published_tool_cache_lock = RLock()

_FORBIDDEN_ARGUMENT_KEYS = frozenset(
    {"workspace_id", "organization_id", "user_id", "tool_revision_id"}
)


def _uuid(value: UUID | str, *, field: str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(value)
    except (AttributeError, ValueError):
        raise AgentHubError("INVALID_TOOL_CONTEXT", f"The {field} is invalid.", 400) from None


def validate_executable_tool_spec(
    spec: Mapping[str, Any], *, enforce_write_governance: bool = True
) -> dict[str, Any]:
    return _validate_executable_tool_spec(spec, enforce_write_governance=enforce_write_governance)


def _source_projection(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Project the already-validated spec's source wiring onto a definition.

    Only the source is read here. Everything that decides whether the call may
    happen at all — effect, risk, approval policy — is read from the same spec
    by the ordinary path, so a remote tool arrives at ToolPolicy exactly as a
    builtin one does.
    """

    if spec["kind"] != "mcp":
        return {"source_kind": ToolSourceKind.BUILTIN}
    block = spec["mcp"]
    return {
        "source_kind": ToolSourceKind.MCP,
        "mcp_connection_id": UUID(block["connection_id"]),
        "mcp_tool_name": block["tool_name"],
        "mcp_output_schema": (
            dict(block["output_schema"]) if block.get("output_schema") is not None else None
        ),
    }


def _strict_input_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(schema)
    if normalized.get("type") not in (None, "object"):
        raise AgentHubError("TOOL_REVISION_INVALID", "The tool input schema is invalid.", 422)
    normalized["type"] = "object"
    # M4-B arguments are a closed object even when an old revision omitted this keyword.
    normalized["additionalProperties"] = False
    return normalized


def _reject_injected_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        if any(str(key) in _FORBIDDEN_ARGUMENT_KEYS for key in value):
            raise AgentHubError("TOOL_ARGUMENT_INVALID", "The tool arguments are invalid.", 422)
        for child in value.values():
            _reject_injected_keys(child)
    elif isinstance(value, list):
        for child in value:
            _reject_injected_keys(child)


async def _safe_span_start(
    sink: TraceSink,
    attributes: Mapping[str, Any],
) -> TraceSpan | None:
    try:
        return timed_span(await sink.start_span("tool.execute", attributes), "tool.execute")
    except Exception:
        logger.warning("tool_trace_start_failed")
        return None


async def _safe_span_end(
    span: TraceSpan | None,
    *,
    attributes: Mapping[str, Any],
    status: str,
    failure_code: str | None,
) -> None:
    if span is None:
        return
    try:
        await span.end(attributes=attributes, status=status, failure_code=failure_code)
    except Exception:
        logger.warning("tool_trace_end_failed")


class PublishedToolResolver:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_definitions(
        self,
        *,
        workspace_id: UUID,
        agent_version_id: UUID,
    ) -> tuple[ToolDefinition, ...]:
        """List the exact hash-verified tool revisions published in a version."""

        version = await self.session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.id == agent_version_id,
            )
        )
        if version is None:
            raise AgentHubError(
                "AGENT_VERSION_NOT_FOUND", "The published agent version was not found.", 404
            )
        if canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash:
            raise AgentHubError(
                "AGENT_VERSION_INTEGRITY_ERROR",
                "The published agent version is invalid.",
                422,
            )
        entries = version.resolved_spec.get("tools", [])
        if not isinstance(entries, list):
            raise AgentHubError(
                "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
            )

        cache_key = (workspace_id, agent_version_id, version.resolved_spec_hash)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        parsed_entries: list[tuple[Mapping[str, Any], UUID]] = []
        revision_ids: list[UUID] = []
        revision_id_set: set[UUID] = set()
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                )
            try:
                revision_id = UUID(str(entry["tool_revision_id"]))
            except (KeyError, ValueError):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                ) from None
            parsed_entries.append((entry, revision_id))
            if revision_id not in revision_id_set:
                revision_ids.append(revision_id)
                revision_id_set.add(revision_id)

        if not parsed_entries:
            definitions = ()
            self._cache_put(cache_key, definitions)
            return definitions

        revisions = await self.session.execute(
            select(ToolRevision).where(
                ToolRevision.workspace_id == workspace_id,
                ToolRevision.id.in_(revision_ids),
            )
        )
        revisions_by_id = {revision.id: revision for revision in revisions.scalars().all()}
        normalized_by_revision: dict[UUID, dict[str, Any]] = {}
        for entry, revision_id in parsed_entries:
            revision = revisions_by_id.get(revision_id)
            if revision is None or revision.spec_hash != entry.get("tool_spec_hash"):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                )
            if revision_id not in normalized_by_revision:
                if canonical_json_hash(revision.spec) != revision.spec_hash:
                    raise AgentHubError(
                        "TOOL_REVISION_INTEGRITY_ERROR", "The tool revision is invalid.", 422
                    )
                normalized_by_revision[revision_id] = validate_executable_tool_spec(revision.spec)

        definitions_by_identity: dict[str, ToolDefinition] = {}
        ordered_identities: list[str] = []
        retrieval = version.resolved_spec.get("retrieval", {})
        if not isinstance(retrieval, Mapping):
            raise AgentHubError(
                "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
            )
        for _entry, revision_id in parsed_entries:
            spec = normalized_by_revision[revision_id]
            identity = spec["identity"]
            if identity in definitions_by_identity:
                continue
            definitions_by_identity[identity] = self._definition_from_spec(
                version=version,
                spec=spec,
                revision_id=revision_id,
                spec_hash=revisions_by_id[revision_id].spec_hash,
                retrieval=retrieval,
            )
            ordered_identities.append(identity)
        definitions = tuple(definitions_by_identity[identity] for identity in ordered_identities)
        self._cache_put(cache_key, definitions)
        return definitions

    async def resolve(
        self,
        *,
        workspace_id: UUID,
        agent_version_id: UUID,
        tool_identity: str,
        effective_snapshot_refs: tuple[Mapping[str, Any], ...] | None = None,
        effective_wiki_publications: tuple[Mapping[str, Any], ...] | None = None,
    ) -> ToolDefinition:
        version = await self.session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.id == agent_version_id,
            )
        )
        if version is None:
            raise AgentHubError(
                "AGENT_VERSION_NOT_FOUND", "The published agent version was not found.", 404
            )
        try:
            if canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash:
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR",
                    "The published tool binding is invalid.",
                    422,
                )
            tool_entries = version.resolved_spec.get("tools", [])
            retrieval = version.resolved_spec.get("retrieval", {})
            if not isinstance(tool_entries, list) or not isinstance(retrieval, Mapping):
                raise TypeError
        except (AttributeError, TypeError):
            raise AgentHubError(
                "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
            ) from None

        if effective_snapshot_refs is None and effective_wiki_publications is None:
            cached = self._cache_get((workspace_id, agent_version_id, version.resolved_spec_hash))
            if cached is not None:
                for definition in cached:
                    if definition.identity == tool_identity:
                        return definition
                raise AgentHubError("UNKNOWN_TOOL", "The published tool was not found.", 404)

        for entry in tool_entries:
            if not isinstance(entry, Mapping):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                )
            revision_id = entry.get("tool_revision_id")
            frozen_hash = entry.get("tool_spec_hash")
            try:
                revision_uuid = UUID(str(revision_id))
            except (AttributeError, ValueError):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                ) from None
            revision = await self.session.scalar(
                select(ToolRevision).where(
                    ToolRevision.workspace_id == workspace_id,
                    ToolRevision.id == revision_uuid,
                )
            )
            if revision is None or revision.spec_hash != frozen_hash:
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
                )
            if canonical_json_hash(revision.spec) != revision.spec_hash:
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR", "The tool revision is invalid.", 422
                )
            spec = validate_executable_tool_spec(revision.spec, enforce_write_governance=False)
            if spec["identity"] != tool_identity:
                continue
            snapshots = (
                list(effective_snapshot_refs)
                if effective_snapshot_refs is not None
                else retrieval.get("knowledge_snapshots", [])
            )
            if not isinstance(snapshots, list):
                snapshots = []
            snapshot_refs = tuple(
                {
                    "snapshot_id": str(item["snapshot_id"]),
                    "snapshot_hash": str(item["snapshot_hash"]),
                }
                for item in snapshots
                if isinstance(item, Mapping)
                and item.get("snapshot_id")
                and item.get("snapshot_hash")
            )
            retrieval_config = dict(retrieval)
            if effective_snapshot_refs is not None:
                retrieval_config.update(
                    {
                        "knowledge_binding_mode": "PINNED",
                        "knowledge_snapshot_ids": [item["snapshot_id"] for item in snapshot_refs],
                        "knowledge_snapshots": list(snapshot_refs),
                    }
                )
            return ToolDefinition(
                identity=spec["identity"],
                revision_id=revision.id,
                spec_hash=revision.spec_hash,
                description=spec["description"],
                input_schema=dict(spec["input_schema"]),
                effect=ToolEffect(spec["effect"]),
                risk_level=ToolRisk(spec["risk_level"]),
                approval_policy=ToolApprovalPolicy(spec["approval_policy"]),
                timeout_seconds=spec["timeout_seconds"],
                snapshot_refs=snapshot_refs,
                retrieval_config=retrieval_config,
                wiki_binding=self._wiki_binding(version.resolved_spec, effective_wiki_publications),
                **_source_projection(spec),
            )
        raise AgentHubError("UNKNOWN_TOOL", "The published tool was not found.", 404)

    @staticmethod
    def _cache_get(key: tuple[UUID, UUID, str]) -> tuple[ToolDefinition, ...] | None:
        with _published_tool_cache_lock:
            definitions = _published_tool_cache.get(key)
            if definitions is not None:
                _published_tool_cache.move_to_end(key)
            return definitions

    @staticmethod
    def _cache_put(key: tuple[UUID, UUID, str], definitions: tuple[ToolDefinition, ...]) -> None:
        with _published_tool_cache_lock:
            _published_tool_cache[key] = definitions
            _published_tool_cache.move_to_end(key)
            while len(_published_tool_cache) > _PUBLISHED_TOOL_CACHE_SIZE:
                _published_tool_cache.popitem(last=False)

    def _definition_from_spec(
        self,
        *,
        version: AgentVersion,
        spec: Mapping[str, Any],
        revision_id: UUID,
        spec_hash: str,
        retrieval: Mapping[str, Any],
        effective_snapshot_refs: tuple[Mapping[str, Any], ...] | None = None,
        effective_wiki_publications: tuple[Mapping[str, Any], ...] | None = None,
    ) -> ToolDefinition:
        snapshots = (
            list(effective_snapshot_refs)
            if effective_snapshot_refs is not None
            else retrieval.get("knowledge_snapshots", [])
        )
        if not isinstance(snapshots, list):
            snapshots = []
        snapshot_refs = tuple(
            {
                "snapshot_id": str(item["snapshot_id"]),
                "snapshot_hash": str(item["snapshot_hash"]),
            }
            for item in snapshots
            if isinstance(item, Mapping) and item.get("snapshot_id") and item.get("snapshot_hash")
        )
        retrieval_config = dict(retrieval)
        if effective_snapshot_refs is not None:
            retrieval_config.update(
                {
                    "knowledge_binding_mode": "PINNED",
                    "knowledge_snapshot_ids": [item["snapshot_id"] for item in snapshot_refs],
                    "knowledge_snapshots": list(snapshot_refs),
                }
            )
        return ToolDefinition(
            identity=spec["identity"],
            revision_id=revision_id,
            spec_hash=spec_hash,
            description=spec["description"],
            input_schema=dict(spec["input_schema"]),
            effect=ToolEffect(spec["effect"]),
            risk_level=ToolRisk(spec["risk_level"]),
            approval_policy=ToolApprovalPolicy(spec["approval_policy"]),
            timeout_seconds=spec["timeout_seconds"],
            snapshot_refs=snapshot_refs,
            retrieval_config=retrieval_config,
            wiki_binding=self._wiki_binding(version.resolved_spec, effective_wiki_publications),
            **_source_projection(spec),
        )

    @staticmethod
    def _wiki_binding(
        resolved_spec: Mapping[str, Any],
        effective_wiki_publications: tuple[Mapping[str, Any], ...] | None,
    ) -> dict[str, str] | None:
        """The frozen Wiki binding a query_wiki handler verifies against.

        The run's frozen publication wins when provided and must match the
        published spec exactly; a drift there means the definition would call a
        publication the run was never frozen to, which is an integrity error
        rather than a runtime decision.
        """

        spec_binding = resolved_spec.get("wiki_binding")
        fields = ("knowledge_base_id", "binding_mode", "wiki_publication_id", "publication_hash")
        if spec_binding is None:
            if effective_wiki_publications:
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR",
                    "The published tool binding is invalid.",
                    422,
                )
            return None
        if not isinstance(spec_binding, Mapping) or not set(fields) <= set(spec_binding):
            raise AgentHubError(
                "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
            )
        if effective_wiki_publications:
            if len(effective_wiki_publications) != 1:
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR",
                    "The published tool binding is invalid.",
                    422,
                )
            frozen_item = dict(effective_wiki_publications[0])
            if not set(fields) <= set(frozen_item) or any(
                str(frozen_item[key]) != str(spec_binding[key]) for key in fields
            ):
                raise AgentHubError(
                    "TOOL_REVISION_INTEGRITY_ERROR",
                    "The published tool binding is invalid.",
                    422,
                )
            return {key: str(frozen_item[key]) for key in fields}
        return {key: str(spec_binding[key]) for key in fields}


class PublishedToolCatalog(PublishedToolResolver):
    """Provider-neutral catalog facade for published tool definitions."""

    async def list(
        self,
        *,
        workspace_id: UUID,
        agent_version_id: UUID,
    ) -> tuple[ToolDefinition, ...]:
        return await self.list_definitions(
            workspace_id=workspace_id,
            agent_version_id=agent_version_id,
        )


class ToolRuntime:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        registry: ToolRegistry | None = None,
        trace_sink: TraceSink | None = None,
        audit_sink: ToolAuditSink | None = None,
        mcp_handler: ToolHandler | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.registry = registry or ToolRegistry()
        self.trace_sink = trace_sink or NoopTraceSink()
        self.audit_sink = audit_sink or NoopToolAuditSink()
        # Injected rather than imported: remote calls need a database session and
        # a cipher, and this runtime stays an orchestrator that owns neither.
        self.mcp_handler = mcp_handler

    def _resolve_handler(self, definition: ToolDefinition) -> ToolHandler | None:
        """Pick who runs this tool, by where its body lives.

        Dispatch reads the published definition's source, never a display label
        and never the identity string, so a remote tool cannot be made to look
        like a builtin one by naming it after one.
        """

        if definition.source_kind is ToolSourceKind.MCP:
            return self.mcp_handler
        return self.registry.resolve(definition.identity)

    async def _evaluation_pep(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        *,
        tool_identity: str,
        arguments: Mapping[str, Any],
        evaluation_agent_run_id: UUID | None,
        execution_id: str | None = None,
    ) -> ToolResult | None:
        """Evaluation PDP/PEP: deny before any handler dispatch; persist a decision receipt.

        Returns a failure ``ToolResult`` when denied (no handler runs), or ``None`` to allow.
        Only invoked when the context is an evaluation execution; ordinary API paths skip it.
        """
        from packages.evaluation.policy.guard import (
            EvaluationDispatchGuard,
            consume_dispatch_permit,
        )
        from packages.evaluation.policy.sandbox import (
            resolve_destination,
            server_config_for_definition,
        )

        server_config: dict[str, Any] = {}
        environment_instance: dict[str, Any] | None = None
        if evaluation_agent_run_id is not None:
            from packages.evaluation.policy.binding import load_binding

            async with self.session_factory() as config_session:
                server_config = await server_config_for_definition(config_session, definition)
                binding = await load_binding(
                    config_session,
                    workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                    agent_run_id=evaluation_agent_run_id,
                )
                if binding is not None and binding.environment_instance_id is not None:
                    environment_instance = {
                        "environment_instance_id": str(binding.environment_instance_id)
                    }
        destination = resolve_destination(
            definition,
            arguments,
            server_config=server_config,
            environment_instance=environment_instance,
        )

        if evaluation_agent_run_id is not None:
            from sqlalchemy import select

            from packages.evaluation.models import (
                EvaluationExperimentCaseResult,
                EvaluationExperimentRun,
            )
            from packages.evaluation.policy.binding import load_binding

            async with self.session_factory() as probe:
                binding = await load_binding(
                    probe,
                    workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                    agent_run_id=evaluation_agent_run_id,
                )
                if binding is None:
                    experiment_run_id = await probe.scalar(
                        select(EvaluationExperimentCaseResult.experiment_run_id).where(
                            EvaluationExperimentCaseResult.workspace_id
                            == _uuid(context.workspace_id, field="workspace_id"),
                            EvaluationExperimentCaseResult.agent_run_id == evaluation_agent_run_id,
                        )
                    )
                    if experiment_run_id is not None:
                        bound_policy = await probe.scalar(
                            select(EvaluationExperimentRun.execution_policy_version_id).where(
                                EvaluationExperimentRun.workspace_id
                                == _uuid(context.workspace_id, field="workspace_id"),
                                EvaluationExperimentRun.id == experiment_run_id,
                            )
                        )
                        if bound_policy is None:
                            # Historical (pre-policy) evaluation runs keep legacy Runtime semantics.
                            return None

        if evaluation_agent_run_id is None:
            # Formal evaluation dispatch REQUIRES a trusted policy binding. Never fall back
            # to ordinary Runtime permissions for an EVALUATION execution context.
            return ToolResult.failure(
                "EVALUATION_BINDING_MISSING",
                "Evaluation execution requires a trusted execution-policy binding.",
            )
        async with self.session_factory() as session:
            guard = EvaluationDispatchGuard(session)
            try:
                decision = await guard.decide(
                    workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                    agent_run_id=evaluation_agent_run_id,
                    effect=definition.effect.value,
                    tool_identity=tool_identity,
                    validated_args=arguments,
                    tool_revision_id=definition.revision_id,
                    resolved_destination=destination,
                )
                if decision.decision == "ALLOW" and decision.permit_id is not None:
                    await consume_dispatch_permit(session, permit_id=UUID(decision.permit_id))
                from packages.evaluation.evidence.collector import (
                    dispatch_args_hash,
                    record_dispatch_fact,
                )

                await record_dispatch_fact(
                    session,
                    workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                    agent_run_id=evaluation_agent_run_id,
                    tool_identity=tool_identity,
                    effect=definition.effect.value,
                    decision=decision.decision,
                    args_hash=dispatch_args_hash(dict(arguments)),
                    source_service="tool_runtime",
                    execution_id=execution_id,
                )
                await session.commit()
            except AgentHubError as exc:
                if exc.code == "EVALUATION_BINDING_MISSING":
                    # Fail closed: an EVALUATION context without a trusted binding is denied.
                    return ToolResult.failure("EVALUATION_BINDING_MISSING", exc.message)
                return ToolResult.failure(exc.code, exc.message)
        if decision.decision != "ALLOW":
            return ToolResult.failure(
                "EVALUATION_DISPATCH_DENIED",
                f"Evaluation dispatch denied: {decision.reason_code}.",
            )
        return None

    async def execute(
        self,
        *,
        context: WorkspaceExecutionContext,
        agent_version_id: UUID | str,
        tool_identity: str,
        arguments: Mapping[str, Any],
        tool_call_id: str,
        effective_snapshot_refs: tuple[Mapping[str, Any], ...] | None = None,
        effective_wiki_publications: tuple[Mapping[str, Any], ...] | None = None,
        selector_binding: SelectorBinding | None = None,
        approval_claim: tuple[UUID, UUID] | None = None,
        seen_chunk_ids: frozenset[str] = frozenset(),
        evaluation_agent_run_id: UUID | None = None,
    ) -> ToolResult:
        if "tool_run" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        version_uuid = _uuid(agent_version_id, field="agent_version_id")
        started = time.perf_counter()
        span = await _safe_span_start(
            self.trace_sink,
            {
                "workspace_id": context.workspace_id,
                "agent_version_id": str(version_uuid),
                "tool_identity": tool_identity,
                "argument_keys": sorted(str(key) for key in arguments)
                if isinstance(arguments, Mapping)
                else [],
            },
        )
        definition: ToolDefinition | None = None
        decision: ToolPolicyDecision | None = None
        result: ToolResult | None = None
        claimed_read = False
        try:
            if not isinstance(arguments, Mapping):
                result = ToolResult.failure(
                    "TOOL_ARGUMENT_INVALID", "The tool arguments are invalid."
                )
            else:
                async with self.session_factory() as session:
                    try:
                        definition = await PublishedToolResolver(session).resolve(
                            workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                            agent_version_id=version_uuid,
                            tool_identity=tool_identity,
                            effective_snapshot_refs=effective_snapshot_refs,
                            effective_wiki_publications=effective_wiki_publications,
                        )
                        _reject_injected_keys(arguments)
                        validator = Draft202012Validator(
                            _strict_input_schema(definition.input_schema)
                        )
                        validator.validate(dict(arguments))
                        if approval_claim is not None and definition.effect is ToolEffect.READ:
                            # A flag from a caller or tool arguments can never substitute
                            # for the exact business claim made by the running graph.
                            from packages.approvals.models import Approval

                            run_id, approval_id = approval_claim
                            claimed_read = (
                                await session.scalar(
                                    select(Approval.id).where(
                                        Approval.id == approval_id,
                                        Approval.run_id == run_id,
                                        Approval.workspace_id
                                        == _uuid(context.workspace_id, field="workspace_id"),
                                        Approval.requested_by
                                        == _uuid(context.user_id, field="user_id"),
                                        Approval.agent_version_id == version_uuid,
                                        Approval.tool_revision_id == definition.revision_id,
                                        Approval.tool_identity == tool_identity,
                                        Approval.canonical_args_hash
                                        == canonical_json_hash(dict(arguments)),
                                        Approval.decision_status == "APPROVED",
                                        Approval.execution_status == "CLAIMED",
                                    )
                                )
                            ) is not None
                    except (ValidationError, SchemaError) as exc:
                        hint = format_validation_hint(
                            exc, definition.input_schema if definition is not None else None
                        )
                        result = ToolResult.failure("TOOL_ARGUMENT_INVALID", hint)
                    except AgentHubError as exc:
                        result = ToolResult.failure(exc.code, exc.message)

                if result is None and definition is not None:
                    if getattr(context, "execution_origin", "API") == "EVALUATION":
                        await check_dispatch()
                        result = await self._evaluation_pep(
                            context,
                            definition,
                            tool_identity=tool_identity,
                            arguments=arguments,
                            evaluation_agent_run_id=evaluation_agent_run_id,
                            execution_id=tool_call_id,
                        )
                if result is None and definition is not None:
                    decision = ToolPolicy.decide(definition)
                    if (
                        approval_claim is not None
                        or decision is ToolPolicyDecision.REQUIRE_APPROVAL
                    ) and not claimed_read:
                        result = ToolResult.failure(
                            "TOOL_APPROVAL_NOT_AVAILABLE",
                            "This tool requires approval before execution.",
                        )
                    else:
                        # Policy first, always. Where the tool runs is decided
                        # only after it has been decided that it may run.
                        handler = self._resolve_handler(definition)
                        if handler is None:
                            result = ToolResult.failure(
                                "UNKNOWN_TOOL", "The requested tool is not registered."
                            )
                        else:
                            execution_context = ToolExecutionContext(
                                workspace_context=context,
                                agent_version_id=version_uuid,
                                tool_call_id=tool_call_id,
                                selector_binding=selector_binding,
                                seen_chunk_ids=seen_chunk_ids,
                            )
                            try:
                                with execution_deadline(definition.timeout_seconds):
                                    async with asyncio.timeout(remaining_call_seconds()):
                                        await check_dispatch()
                                        data = await handler(
                                            execution_context,
                                            definition,
                                            arguments,
                                            self.session_factory,
                                        )
                                result = ToolResult.success(data)
                            except TimeoutError:
                                result = ToolResult.failure(
                                    "TOOL_TIMEOUT", "The tool execution timed out."
                                )
                            except ToolHandlerError as exc:
                                result = ToolResult.failure(exc.code, exc.message)
                            except Exception:
                                logger.warning("tool_handler_failed", exc_info=True)
                                result = ToolResult.failure(
                                    "TOOL_EXECUTION_FAILED", "The tool execution failed."
                                )
        except AgentHubError as exc:
            result = ToolResult.failure(exc.code, exc.message)
        except Exception:
            logger.warning("tool_runtime_failed", exc_info=True)
            result = ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")

        if result is None:
            result = ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")

        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        result = ToolResult(
            status=result.status,
            data=result.data,
            error_code=result.error_code,
            safe_message=result.safe_message,
            data_trust="UNTRUSTED",
            duration_ms=duration_ms,
            evidence_refs=(
                evidence_refs(result.data)
                if definition is not None
                and definition.source_kind is ToolSourceKind.BUILTIN
                and definition.identity in RAG_EVIDENCE_TOOL_IDENTITIES
                else ()
            ),
        )
        if (
            evaluation_agent_run_id is not None
            and getattr(context, "execution_origin", "API") == "EVALUATION"
            and definition is not None
            and definition.identity in RAG_EVIDENCE_TOOL_IDENTITIES
            and result.status is ToolResultStatus.SUCCESS
        ):
            try:
                from packages.evaluation.evidence.collector import record_knowledge_fact

                async with self.session_factory() as evidence_session:
                    await record_knowledge_fact(
                        evidence_session,
                        workspace_id=_uuid(context.workspace_id, field="workspace_id"),
                        agent_run_id=evaluation_agent_run_id,
                        tool_identity=definition.identity,
                        result_count=len(result.evidence_refs),
                    )
                    await evidence_session.commit()
            except Exception:
                logger.warning("knowledge_evidence_record_failed", exc_info=True)
        audit = ToolAudit(
            tool_identity=tool_identity,
            tool_revision_id=str(definition.revision_id) if definition else None,
            agent_version_id=str(version_uuid),
            decision=decision.value if decision else None,
            status=result.status.value,
            error_code=result.error_code,
            duration_ms=duration_ms,
            argument_keys=tuple(
                sorted(str(key) for key in arguments) if isinstance(arguments, Mapping) else []
            ),
        )
        metadata = assert_safe_metadata(audit.metadata())
        await record_tool_audit(
            self.audit_sink,
            context,
            agent_version_id=version_uuid,
            tool_call_id=tool_call_id,
            metadata=metadata,
        )
        await _safe_span_end(
            span,
            attributes={
                "workspace_id": context.workspace_id,
                "agent_version_id": str(version_uuid),
                "tool_identity": tool_identity,
                "tool_revision_id": str(definition.revision_id) if definition else None,
                "decision": decision.value if decision else None,
                "status": result.status.value,
                "error_code": result.error_code,
                "duration_ms": duration_ms,
                "argument_keys": metadata["argument_keys"],
            },
            status="ok" if result.status is ToolResultStatus.SUCCESS else "error",
            failure_code=result.error_code,
        )
        return result


__all__ = [
    "PublishedToolCatalog",
    "PublishedToolResolver",
    "ToolRuntime",
    "validate_executable_tool_spec",
]
