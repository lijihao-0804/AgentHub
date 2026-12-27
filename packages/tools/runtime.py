"""M4-B published-version-bound READ tool execution runtime."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from threading import RLock
from typing import Any
from uuid import UUID

import anyio
from jsonschema import Draft202012Validator, SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.models import AgentVersion, ToolRevision
from packages.control_plane.audit import assert_safe_metadata
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import execution_deadline, remaining_call_seconds
from packages.core.execution_context.dispatch import check_dispatch, current_dispatch_fence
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
from packages.tools.dispatch_policy import (
    ClaimedReadFence,
    DispatchEnforcement,
    DispatchRequest,
    ToolDispatchPolicy,
)
from packages.tools.error_hints import format_validation_hint
from packages.tools.errors import ToolHandlerError
from packages.tools.policy import ToolPolicy, ToolPolicyDecision
from packages.tools.projections import evidence_refs, safe_argument_keys
from packages.tools.registry import ToolHandler, ToolRegistry
from packages.tools.validation import effective_input_schema
from packages.tools.validation import (
    validate_executable_tool_spec as _validate_executable_tool_spec,
)

logger = logging.getLogger(__name__)

_PUBLISHED_TOOL_CACHE_SIZE = 128
_published_tool_cache: OrderedDict[tuple[UUID, UUID, str, bool], tuple[ToolDefinition, ...]] = (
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
        return deepcopy(await self._load(version, workspace_id, agent_version_id, strict=True))

    async def _load(
        self, version: AgentVersion, workspace_id: UUID, agent_version_id: UUID, *, strict: bool
    ) -> tuple[ToolDefinition, ...]:
        # Keep cached nested schemas private. Only strict entries may serve publication.
        entries = version.resolved_spec.get("tools", [])
        if not isinstance(entries, list):
            raise AgentHubError(
                "TOOL_REVISION_INTEGRITY_ERROR", "The published tool binding is invalid.", 422
            )

        base = workspace_id, agent_version_id, version.resolved_spec_hash
        if not strict:
            published = self._cache_get((*base, True))
            if published is not None:
                return published
        cache_key = (*base, strict)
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
                normalized_by_revision[revision_id] = validate_executable_tool_spec(
                    revision.spec, enforce_write_governance=strict
                )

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
        self._cache_put(cache_key, deepcopy(definitions))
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

        definitions = await self._load(version, workspace_id, agent_version_id, strict=False)
        for definition in definitions:
            if definition.identity != tool_identity:
                continue
            selected = deepcopy(definition)
            if effective_snapshot_refs is not None:
                # Rebind snapshots without restoring version-wide selector settings.
                refs, config = self._retrieval_binding(
                    selected.retrieval_config, effective_snapshot_refs
                )
                selected = replace(selected, snapshot_refs=refs, retrieval_config=deepcopy(config))
            if effective_wiki_publications is not None:
                binding = self._wiki_binding(version.resolved_spec, effective_wiki_publications)
                selected = replace(selected, wiki_binding=binding)
            return selected
        raise AgentHubError("UNKNOWN_TOOL", "The published tool was not found.", 404)

    @staticmethod
    def _cache_get(key: tuple[UUID, UUID, str, bool]) -> tuple[ToolDefinition, ...] | None:
        with _published_tool_cache_lock:
            definitions = _published_tool_cache.get(key)
            if definitions is not None:
                _published_tool_cache.move_to_end(key)
            return definitions

    @staticmethod
    def _cache_put(
        key: tuple[UUID, UUID, str, bool], definitions: tuple[ToolDefinition, ...]
    ) -> None:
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
    ) -> ToolDefinition:
        snapshot_refs, retrieval_config = self._retrieval_binding(retrieval, None)
        source = _source_projection(spec)
        if (
            source["source_kind"] is not ToolSourceKind.BUILTIN
            or spec["identity"] != "search_knowledge"
        ):
            retrieval_config.pop("evidence_set_selector", None)
            retrieval_config.pop("per_hop_complementary", None)
        return ToolDefinition(
            identity=spec["identity"],
            revision_id=revision_id,
            spec_hash=spec_hash,
            description=spec["description"],
            input_schema=effective_input_schema(spec["input_schema"]),
            effect=ToolEffect(spec["effect"]),
            risk_level=ToolRisk(spec["risk_level"]),
            approval_policy=ToolApprovalPolicy(spec["approval_policy"]),
            timeout_seconds=spec["timeout_seconds"],
            snapshot_refs=snapshot_refs,
            retrieval_config=retrieval_config,
            wiki_binding=self._wiki_binding(version.resolved_spec, None),
            **source,
        )

    @staticmethod
    def _retrieval_binding(
        retrieval: Mapping[str, Any],
        effective_snapshot_refs: tuple[Mapping[str, Any], ...] | None,
    ) -> tuple[tuple[dict[str, str], ...], dict[str, Any]]:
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
        return snapshot_refs, retrieval_config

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


class ToolRuntime(DispatchEnforcement):
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        tool_policy: ToolDispatchPolicy | None = None,
        registry: ToolRegistry | None = None,
        trace_sink: TraceSink | None = None,
        audit_sink: ToolAuditSink | None = None,
        mcp_handler: ToolHandler | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.tool_policy = tool_policy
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
        argument_keys = safe_argument_keys(arguments) if isinstance(arguments, Mapping) else []
        span = None
        definition: ToolDefinition | None = None
        decision: ToolPolicyDecision | None = None
        result: ToolResult | None = None
        request = None
        simulated = None
        claimed_read_key = None
        cancelled = None
        try:
            span = await _safe_span_start(
                self.trace_sink,
                {
                    "workspace_id": context.workspace_id,
                    "agent_version_id": str(version_uuid),
                    "tool_identity": tool_identity,
                    "argument_keys": argument_keys,
                },
            )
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
                            definition.input_schema, registry=Registry()
                        )
                        validator.validate(dict(arguments))
                        if approval_claim is not None and definition.effect is ToolEffect.READ:
                            # A flag from a caller or tool arguments can never substitute
                            # for the exact business claim made by the running graph.
                            from packages.approvals.models import Approval

                            run_id, approval_id = approval_claim
                            if (
                                evaluation_agent_run_id is not None
                                and run_id != evaluation_agent_run_id
                            ):
                                raise AgentHubError(
                                    "EVALUATION_BINDING_CORRUPT", "Approval run mismatch.", 409
                                )
                            claimed_read_key = await session.scalar(
                                select(Approval.logical_action_id).where(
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
                            fence = current_dispatch_fence()
                            if (
                                not claimed_read_key
                                or not isinstance(fence, ClaimedReadFence)
                                or fence.claim != approval_claim
                            ):
                                raise AgentHubError(
                                    "TOOL_APPROVAL_NOT_AVAILABLE", "Read claim unavailable.", 409
                                )
                            restored = await fence.restore_context(session, context)
                            if restored.execution_origin == "EVALUATION":
                                context = restored
                                evaluation_agent_run_id = run_id
                            elif (
                                context.execution_origin == "EVALUATION"
                                or evaluation_agent_run_id is not None
                            ):
                                raise AgentHubError(
                                    "EVALUATION_BINDING_CORRUPT", "Approval origin mismatch.", 409
                                )
                    except (Unresolvable, RecursionError):
                        result = ToolResult.failure("TOOL_REVISION_INVALID", "Invalid tool schema.")
                    except (ValidationError, SchemaError) as exc:
                        hint = format_validation_hint(
                            exc, definition.input_schema if definition is not None else None
                        )
                        result = ToolResult.failure("TOOL_ARGUMENT_INVALID", hint)
                    except AgentHubError as exc:
                        result = ToolResult.failure(exc.code, exc.message)

                if result is None and definition is not None:
                    if self._requires_policy(context, evaluation_agent_run_id):
                        request = DispatchRequest(
                            context,
                            evaluation_agent_run_id,
                            definition,
                            arguments,
                            "tool_runtime",
                            claimed_read_key or tool_call_id,
                            claimed_read_key,
                        )
                        request, simulated = await self._authorize_dispatch(request)
                    decision = ToolPolicy.decide(definition)
                    if (
                        approval_claim is not None
                        or decision is ToolPolicyDecision.REQUIRE_APPROVAL
                    ) and not claimed_read_key:
                        result = ToolResult.failure(
                            "TOOL_APPROVAL_NOT_AVAILABLE",
                            "This tool requires approval before execution.",
                        )
                    elif simulated is not None:
                        result = ToolResult.success(simulated)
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
        except asyncio.CancelledError as exc:
            cancelled = exc
            result = ToolResult.failure("CANCELLED", "Tool execution was cancelled.")
        except AgentHubError as exc:
            result = ToolResult.failure(exc.code, exc.message)
        except Exception:
            logger.warning("tool_runtime_failed", exc_info=True)
            result = ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")

        if result is None:
            result = ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")

        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        knowledge_tool = (
            definition is not None
            and definition.source_kind is ToolSourceKind.BUILTIN
            and definition.identity in RAG_EVIDENCE_TOOL_IDENTITIES
        )
        result = ToolResult(
            status=result.status,
            data=result.data,
            error_code=result.error_code,
            safe_message=result.safe_message,
            data_trust="UNTRUSTED",
            duration_ms=duration_ms,
            evidence_refs=evidence_refs(result.data) if knowledge_tool else (),
        )
        audit = ToolAudit(
            tool_identity=tool_identity,
            source_kind=definition.source_kind if definition else None,
            tool_revision_id=str(definition.revision_id) if definition else None,
            agent_version_id=str(version_uuid),
            decision=decision.value if decision else None,
            status=result.status.value,
            error_code=result.error_code,
            duration_ms=duration_ms,
            argument_keys=tuple(argument_keys),
        )
        metadata = assert_safe_metadata(audit.metadata(), resource_type="tool")
        try:
            if cancelled is None and request is not None and decision is not None:
                await self._record_result(
                    request,
                    result.status.value,
                    simulated=simulated is not None,
                    knowledge_count=len(result.evidence_refs)
                    if knowledge_tool
                    and result.status is ToolResultStatus.SUCCESS
                    and simulated is None
                    else None,
                )
        except asyncio.CancelledError as exc:
            cancelled = exc
            metadata.update(status=ToolResultStatus.ERROR.value, error_code="CANCELLED")
        finally:
            # Keep request-local trace context. Bound each cleanup independently
            # so a stalled audit sink cannot prevent span closure on cancellation.
            cleanup_timeout = 2 if cancelled is not None else None
            try:
                with anyio.move_on_after(cleanup_timeout, shield=True):
                    await record_tool_audit(
                        self.audit_sink,
                        context,
                        agent_version_id=version_uuid,
                        tool_call_id=tool_call_id,
                        metadata=metadata,
                    )
            except asyncio.CancelledError as exc:
                cancelled = exc
                metadata.update(status=ToolResultStatus.ERROR.value, error_code="CANCELLED")
            finally:
                with anyio.move_on_after(2 if cancelled is not None else None, shield=True):
                    await _safe_span_end(
                        span,
                        attributes={
                            "workspace_id": context.workspace_id,
                            "agent_version_id": str(version_uuid),
                            "tool_identity": tool_identity,
                            "tool_revision_id": str(definition.revision_id) if definition else None,
                            "decision": decision.value if decision else None,
                            "status": metadata["status"],
                            "error_code": metadata["error_code"],
                            "duration_ms": duration_ms,
                            "argument_keys": metadata["argument_keys"],
                        },
                        status="ok"
                        if metadata["status"] == ToolResultStatus.SUCCESS.value
                        else "error",
                        failure_code=metadata["error_code"],
                    )
        if cancelled is not None:
            raise cancelled
        return result


__all__ = [
    "PublishedToolCatalog",
    "PublishedToolResolver",
    "ToolRuntime",
    "validate_executable_tool_spec",
]
