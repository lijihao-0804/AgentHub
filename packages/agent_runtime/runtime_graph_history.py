"""Run-bound thread history, evidence verification and frozen memory reads."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, tuple_, update
from sqlalchemy.exc import SQLAlchemyError

from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.frozen import FrozenAgentSpec
from packages.agent_runtime.history_checkpoint import verify_history_checkpoint_binding
from packages.agent_runtime.history_evidence import validate_history_evidence
from packages.agent_runtime.memory_tools import MAX_SEARCH_RESULTS
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_projection import AgentRunState, _is_uuid, _memory_message
from packages.agent_runtime.wiki_history_evidence import validate_wiki_history_evidence
from packages.agent_runtime.work_layer import (
    HISTORY_SOURCE_MAX_TURNS,
    ThreadHistorySourceIncompleteError,
    ThreadHistorySourceIntegrityError,
    ThreadHistorySourceManifest,
)
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.models import DocumentChunk, KnowledgeSnapshotItem
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.memory.contracts import (
    MAX_INJECTED_MEMORIES,
    MemorySnapshotIntegrityError,
    SelectedMemory,
    memory_content_hash,
)
from packages.memory.selection_policy import (
    MEMORY_SELECTION_LIMITATION_CODES,
    SUPPORTED_MEMORY_SELECTION_POLICIES,
    InvalidMemorySelectionPolicy,
    apply_memory_selection_policy,
)
from packages.model_gateway.contracts import ModelMessage
from packages.tools.contracts import ToolResult

logger = logging.getLogger(__name__)


class _RuntimeGraphHistoryMixin:
    async def _thread_history(
        self, workspace_id: UUID
    ) -> tuple[list[ModelMessage], dict[str, Any] | None]:
        """Rebuild the earlier conversation, or return nothing at all.

        This reads only turns that have already finished, so it is
        deterministic: the same run assembled twice — after a crash, after a
        durable approval resume — sees the same history. Nothing is summarized
        and nothing is embedded; what does not fit is dropped later by the
        budget policy, and the PREPARE step records how much was dropped so the
        answer to "why did it forget" is a lookup rather than a guess.
        """

        thread_id = getattr(self.run, "thread_id", None)
        provider = self.service.thread_context_provider
        if thread_id is None or provider is None:
            return [], None
        max_turns = self.service.thread_context_max_turns
        conversation = await provider.conversation(
            workspace_id=workspace_id,
            thread_id=thread_id,
            before_run_id=self.run.id,
            max_turns=max_turns,
        )
        messages: list[ModelMessage] = []
        for turn in conversation.turns:
            messages.append(ModelMessage(role="user", content=turn.user_input))
            content = turn.final_output
            if turn.artifact_refs:
                content = "\n".join((content, *turn.artifact_refs))
            messages.append(ModelMessage(role="assistant", content=content))
        metadata = {
            "thread_id": str(thread_id),
            "turns_available": conversation.turns_available,
            "turns_included": len(conversation.turns),
            "turns_dropped_by_window": max(
                conversation.turns_available - len(conversation.turns), 0
            ),
            "max_turns": max_turns,
        }
        return messages, metadata

    async def _memories(
        self, spec: FrozenAgentSpec, *, workspace_id: UUID, agent_id: UUID
    ) -> tuple[list[ModelMessage], dict[str, Any] | None]:
        """Resolve long-term memory once per run, then never again.

        The first PREPARE selects and writes the chosen ids into
        ``agent_runs.effective_memory_snapshot``. Every later PREPARE of the
        same run -- a durable approval resume, a replay -- loads exactly those
        ids instead of re-querying, including ones that have since been
        superseded or invalidated, because the question a replay answers is
        "what was this run given", not "what would it be given now". ADR-011.

        The snapshot is an object rather than a list so that "selected nothing"
        is distinguishable from "has not selected yet"; both are falsy as a
        list, and the difference is the whole determinism claim.
        """

        selector = self.service.memory_selector
        memory_config = spec.runtime.get("memory", {})
        if not memory_config.get("long_term_memory", False):
            return [], None
        if selector is None:
            return [], None
        private = memory_config.get("scope") == "USER"
        owner_user_id = self.run.created_by if private else None
        if private and not isinstance(owner_user_id, UUID):
            raise AgentHubError("AGENT_RUN_FORBIDDEN", "Private memory requires a run owner.", 403)
        selection_policy = memory_config.get("selection_policy")
        if selection_policy is not None and (
            not isinstance(selection_policy, str)
            or selection_policy not in SUPPORTED_MEMORY_SELECTION_POLICIES
        ):
            raise AgentHubError(
                "INVALID_MEMORY_SELECTION_POLICY",
                "The frozen memory selection policy is unsupported.",
                422,
            )
        snapshot = getattr(self.run, "effective_memory_snapshot", None) or {}
        if not isinstance(snapshot, Mapping):
            raise AgentHubError(
                "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                "The frozen memory snapshot is invalid.",
                422,
            )
        frozen = "selected_at" in snapshot
        if frozen:
            raw_ids = snapshot.get("memory_ids", [])
            if not isinstance(raw_ids, list):
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot is invalid.",
                    422,
                )
            hashed = "memory_content_hashes" in snapshot
            invalid_ids = [value for value in raw_ids if not _is_uuid(value)]
            if hashed and invalid_ids:
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot contains an invalid memory id.",
                    422,
                )
            memory_ids = tuple(UUID(value) for value in raw_ids if _is_uuid(value))
            memory_hashes = snapshot.get("memory_content_hashes")
            if hashed and not isinstance(memory_hashes, Mapping):
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot hashes are invalid.",
                    422,
                )
            try:
                if hashed:
                    selected = await selector.load(
                        workspace_id=workspace_id,
                        memory_ids=memory_ids,
                        agent_id=agent_id,
                        owner_user_id=owner_user_id,
                        memory_content_hashes=dict(memory_hashes),
                    )
                else:
                    selected = await selector.load(
                        workspace_id=workspace_id,
                        memory_ids=memory_ids,
                        agent_id=agent_id,
                        owner_user_id=owner_user_id,
                    )
            except MemorySnapshotIntegrityError as error:
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot no longer matches stored memory.",
                    422,
                ) from error
        else:
            candidates = await selector.select(
                workspace_id=workspace_id,
                agent_id=agent_id,
                query=self.run.input_text,
                limit=MAX_INJECTED_MEMORIES,
                owner_user_id=owner_user_id,
            )
            try:
                selected = apply_memory_selection_policy(
                    candidates,
                    query=self.run.input_text,
                    policy=selection_policy,
                )
            except InvalidMemorySelectionPolicy as error:
                raise AgentHubError(
                    "INVALID_MEMORY_SELECTION_POLICY",
                    "The frozen memory selection policy is unsupported.",
                    422,
                ) from error
            await self._freeze_memory_snapshot(selected, workspace_id=workspace_id)
            memory_ids = tuple(item.id for item in selected)
        metadata = {
            "memory_count": len(selected),
            "replayed_from_snapshot": frozen,
        }
        if selection_policy is not None:
            metadata["memory_selection"] = {
                "policy": selection_policy,
                "source": "FROZEN_SNAPSHOT" if frozen else "LIVE_SELECTION",
                "filter_applied": not frozen,
                "semantic_relevance": False,
                "limitations": list(MEMORY_SELECTION_LIMITATION_CODES),
                **({} if frozen else {"candidate_count": len(candidates)}),
                "selected_count": len(selected),
            }
        if not selected:
            return [], metadata
        return [_memory_message(selected, private=private)], metadata

    async def _freeze_memory_snapshot(
        self, selected: tuple[SelectedMemory, ...], *, workspace_id: UUID
    ) -> None:
        payload = {
            "selected_at": datetime.now(UTC).isoformat(),
            "memory_ids": [str(item.id) for item in selected],
            "memory_content_hashes": {
                str(item.id): item.content_hash or memory_content_hash(item.content)
                for item in selected
            },
        }
        async with self.service.session_factory() as session:
            await session.execute(
                update(AgentRun)
                .where(AgentRun.workspace_id == workspace_id, AgentRun.id == self.run.id)
                .values(effective_memory_snapshot=payload)
            )
            await session.commit()
        # The in-memory run object is detached; keep it consistent so a second
        # PREPARE inside the same process takes the replay branch.
        self.run.effective_memory_snapshot = payload

    async def _install_thread_history_snapshot(
        self, candidate: dict[str, Any], *, workspace_id: UUID
    ) -> dict[str, Any]:
        """Atomically install the first history view and return the winner.

        Concurrent preparers must use the same winner, including the empty
        view. Source verification is performed when that manifest is read.
        """
        async with self.service.session_factory() as session:
            row = await session.scalar(
                select(AgentRun)
                .where(AgentRun.workspace_id == workspace_id, AgentRun.id == self.run.id)
                .with_for_update()
            )
            if row is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The run was not found.", 404)
            snapshot = row.effective_thread_history_snapshot
            if snapshot is None:
                row.effective_thread_history_snapshot = candidate
                snapshot = candidate
                await session.commit()
            if not isinstance(snapshot, dict):
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "The frozen history is invalid.", 422
                )
        self.run.effective_thread_history_snapshot = snapshot
        return snapshot

    async def _frozen_thread_history(
        self,
        workspace_id: UUID,
        *,
        summary_source_policy: str | None = None,
    ):
        """Read or install the source identities once, then replay those identities."""
        thread_id = getattr(self.run, "thread_id", None)
        if thread_id is None:
            return None
        provider = self.service.thread_context_provider
        if (
            provider is None
            or not hasattr(provider, "history_sources")
            or not hasattr(provider, "replay_history_sources")
        ):
            raise AgentHubError(
                "AGENT_HISTORY_SOURCE_UNAVAILABLE", "Thread history is unavailable.", 422
            )
        try:
            snapshot = getattr(self.run, "effective_thread_history_snapshot", None)
            if snapshot is None:
                current = await provider.history_sources(
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    before_run_id=self.run.id,
                    max_turns=HISTORY_SOURCE_MAX_TURNS,
                    summary_source_policy=summary_source_policy,
                )
                if current.source_manifest is None:
                    raise ThreadHistorySourceIntegrityError("Missing thread history scope")
                snapshot = await self._install_thread_history_snapshot(
                    {"source": current.source_manifest.to_manifest()}, workspace_id=workspace_id
                )
            if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("source"), Mapping):
                raise ThreadHistorySourceIntegrityError("Invalid frozen source manifest")
            frozen = ThreadHistorySourceManifest.from_manifest(snapshot["source"])
            if (
                frozen.scope.workspace_id != workspace_id
                or frozen.scope.thread_id != thread_id
                or frozen.scope.before_run_id != self.run.id
            ):
                raise ThreadHistorySourceIntegrityError("Frozen thread history scope mismatch")
            conversation = await provider.replay_history_sources(
                manifest=snapshot["source"],
                summary_source_policy=summary_source_policy,
            )
            if (
                any(
                    message.role == "tool"
                    for turn in conversation.turns
                    for message in turn.messages
                )
                and "tool_run" not in self.context.permissions
            ):
                raise AgentHubError("FORBIDDEN", "Tool history is not authorized.", 403)
            if any(turn.artifact_ids for turn in conversation.turns) and (
                "workspace_read" not in self.context.permissions
            ):
                raise AgentHubError("FORBIDDEN", "Historical artifacts are not authorized.", 403)
            if any(turn.evidence_registry for turn in conversation.turns) and (
                "knowledge_run" not in self.context.permissions
            ):
                raise AgentHubError("FORBIDDEN", "Historical evidence is not authorized.", 403)
            return conversation
        except ThreadHistorySourceIncompleteError:
            raise AgentHubError(
                "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                "A complete historical tool exchange is unavailable.",
                422,
            ) from None
        except (ThreadHistorySourceIntegrityError, TypeError, ValueError):
            raise AgentHubError(
                "AGENT_HISTORY_SNAPSHOT_INVALID", "The frozen thread history is invalid.", 422
            ) from None

    async def _install_thread_history_plan(
        self, plan: dict[str, Any], *, workspace_id: UUID
    ) -> None:
        async with self.service.session_factory() as session:
            row = await session.scalar(
                select(AgentRun)
                .where(AgentRun.workspace_id == workspace_id, AgentRun.id == self.run.id)
                .with_for_update()
            )
            if row is None or not isinstance(row.effective_thread_history_snapshot, dict):
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "The frozen thread history is invalid.", 422
                )
            snapshot = dict(row.effective_thread_history_snapshot)
            existing = snapshot.get("plan")
            if existing is not None and existing != plan:
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "The frozen history plan changed.", 422
                )
            if existing is None:
                snapshot["plan"] = plan
                row.effective_thread_history_snapshot = snapshot
                await session.commit()
        self.run.effective_thread_history_snapshot = snapshot

    async def _verify_history_checkpoint_binding(
        self, state: AgentRunState, *, workspace_id: UUID
    ) -> None:
        """Recheck a checkpoint's frozen history against its authoritative Run.

        Older M3 checkpoints predate this binding and keep their previous
        behavior; an enabled summary policy cannot use that legacy fallback.
        This verifies a state binding, not an exact LangGraph checkpoint ID.
        """
        if self.run.workspace_id != workspace_id:
            raise AgentHubError("FORBIDDEN", "The run workspace changed.", 403)
        snapshot = await verify_history_checkpoint_binding(
            self.service.session_factory, run=self.run, state=state
        )
        if snapshot is not None:
            self.run.effective_thread_history_snapshot = snapshot

    async def _history_evidence_registry(self, conversation, *, workspace_id: UUID):
        """Reauthorize compact historical evidence against the current Run binding."""
        merged: dict[str, dict[str, Any]] = {}
        current_bindings = getattr(self.run, "effective_knowledge_snapshots", None) or []
        current_wiki = getattr(self.run, "effective_wiki_publications", None) or []
        # This cache lives only for this call. Permission and source ACL proof
        # must be rebuilt whenever history validation is entered.
        wiki_publication_cache: dict[tuple[UUID, UUID, UUID, str], Any] = {}
        validated_pairs: dict[tuple[str, str], str] = {}
        checks: list[tuple[str, str, str, str]] = []
        for turn in conversation.turns:
            rag_calls = {
                call.name
                for message in turn.messages
                for call in message.tool_calls
                if call.name in RAG_EVIDENCE_TOOL_IDENTITIES
            }
            if rag_calls and "knowledge_run" not in self.context.permissions:
                raise AgentHubError("FORBIDDEN", "Historical evidence is not authorized.", 403)
            registry = turn.evidence_registry or {}
            has_wiki_evidence = isinstance(registry, Mapping) and any(
                isinstance(entry, Mapping)
                and isinstance(entry.get("record"), Mapping)
                and entry["record"].get("origin") == "WIKI_DERIVED"
                for entry in registry.values()
            )
            if rag_calls:
                try:
                    if "query_wiki" in rag_calls or has_wiki_evidence:
                        try:
                            context_workspace_id = UUID(str(self.context.workspace_id))
                        except (AttributeError, TypeError, ValueError):
                            context_workspace_id = None
                        if context_workspace_id != workspace_id:
                            raise AgentHubError(
                                "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                                "Historical evidence cannot be verified for the current run.",
                                422,
                            )
                        async with self.service.session_factory() as session:
                            registry = await validate_wiki_history_evidence(
                                session,
                                self.context,
                                workspace_id=workspace_id,
                                messages=turn.messages,
                                registry=registry,
                                source_knowledge_snapshots=turn.source_knowledge_snapshots,
                                current_knowledge_snapshots=current_bindings,
                                source_wiki_publications=turn.source_wiki_publications,
                                current_wiki_publications=current_wiki,
                                permissions=self.context.permissions,
                                publication_cache=wiki_publication_cache,
                            )
                    else:
                        registry = validate_history_evidence(
                            turn.messages,
                            registry,
                            turn.source_knowledge_snapshots,
                            current_bindings,
                            turn.source_wiki_publications,
                            current_wiki,
                            self.context.permissions,
                        )
                except AgentHubError as error:
                    if error.code == "FORBIDDEN":
                        raise
                    raise AgentHubError(
                        "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                        "Historical evidence cannot be verified for the current run.",
                        422,
                    ) from None
            elif registry:
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID",
                    "Historical evidence has no source message.",
                    422,
                )
            if not registry:
                continue
            if "knowledge_run" not in self.context.permissions:
                raise AgentHubError("FORBIDDEN", "Historical evidence is not authorized.", 403)
            if set(merged).intersection(registry):
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence identities collide.", 422
                )
            for entry in registry.values():
                if not isinstance(entry, Mapping):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence is invalid.", 422
                    )
                ref, record = entry.get("reference"), entry.get("record")
                if not isinstance(ref, Mapping) or not isinstance(record, Mapping):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence is invalid.", 422
                    )
                if record.get("origin") == "WIKI_DERIVED":
                    if "query_wiki" not in rag_calls:
                        raise AgentHubError(
                            "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                            "Historical Wiki evidence has no matching tool result.",
                            422,
                        )
                    continue
                try:
                    kb, snapshot = (
                        str(UUID(str(ref["knowledge_base_id"]))),
                        str(UUID(str(ref["snapshot_id"]))),
                    )
                    revision, chunk = str(UUID(str(ref["document_revision_id"]))), ref["chunk_id"]
                    if not isinstance(chunk, str) or not chunk:
                        raise ValueError("invalid chunk")
                except (KeyError, TypeError, ValueError):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence is invalid.", 422
                    ) from None

                def matching_hash(bindings, kb_id, snapshot_id):
                    matches = [
                        item
                        for item in bindings
                        if isinstance(item, Mapping)
                        and str(item.get("knowledge_base_id")) == kb_id
                        and str(item.get("snapshot_id")) == snapshot_id
                    ]
                    if len(matches) != 1:
                        return None
                    return matches[0].get("snapshot_hash") or matches[0].get(
                        "snapshot_content_hash"
                    )

                source_hash = matching_hash(turn.source_knowledge_snapshots, kb, snapshot)
                current_hash = matching_hash(current_bindings, kb, snapshot)
                if not isinstance(source_hash, str) or source_hash != current_hash:
                    raise AgentHubError(
                        "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                        "Historical evidence is outside the current snapshot.",
                        422,
                    )
                validated_pairs[(kb, snapshot)] = source_hash
                checks.append((kb, snapshot, revision, chunk))
            merged.update(registry)
        if not merged:
            return merged
        async with self.service.session_factory() as session:
            for (kb, snapshot), expected_hash in validated_pairs.items():
                resolved = await KnowledgeSnapshotService().resolve_snapshot(
                    session, self.context, UUID(kb), UUID(snapshot)
                )
                if resolved.content_hash != expected_hash:
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical snapshot changed.", 422
                    )
            # Check source membership in bounded batches rather than issuing a
            # database round trip for every historical evidence fragment.
            expected = {
                (UUID(kb), UUID(snapshot), UUID(revision), chunk)
                for kb, snapshot, revision, chunk in checks
            }
            pending = sorted(expected, key=lambda item: tuple(map(str, item)))
            found: set[tuple[Any, ...]] = set()
            for start in range(0, len(pending), 200):
                rows = await session.execute(
                    select(
                        DocumentChunk.knowledge_base_id,
                        KnowledgeSnapshotItem.snapshot_id,
                        DocumentChunk.document_revision_id,
                        DocumentChunk.chunk_id,
                    )
                    .join(
                        KnowledgeSnapshotItem,
                        (KnowledgeSnapshotItem.workspace_id == DocumentChunk.workspace_id)
                        & (
                            KnowledgeSnapshotItem.knowledge_base_id
                            == DocumentChunk.knowledge_base_id
                        )
                        & (
                            KnowledgeSnapshotItem.document_revision_id
                            == DocumentChunk.document_revision_id
                        ),
                    )
                    .where(
                        DocumentChunk.workspace_id == workspace_id,
                        tuple_(
                            DocumentChunk.knowledge_base_id,
                            KnowledgeSnapshotItem.snapshot_id,
                            DocumentChunk.document_revision_id,
                            DocumentChunk.chunk_id,
                        ).in_(pending[start : start + 200]),
                    )
                )
                found.update(tuple(row) for row in rows)
            if found != expected:
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID",
                    "Historical evidence source is unavailable.",
                    422,
                )
        return merged

    def _thread_history_search_enabled(self, spec: FrozenAgentSpec) -> bool:
        """Three conditions, all of them necessary.

        The published version must have asked for it, the run must belong to a
        thread, and composition must have wired a searcher. Missing any one of
        them means the tool is not offered at all rather than offered and then
        failing: a tool the model can see but cannot use is worse than no tool,
        because the model will spend a round finding that out.
        """

        if not spec.runtime.get("memory", {}).get("thread_history_search", False):
            return False
        if getattr(self.run, "thread_id", None) is None:
            return False
        return getattr(self.service.thread_context_provider, "search", None) is not None

    async def _search_thread_history(
        self, arguments: Mapping[str, Any], *, workspace_id: UUID
    ) -> ToolResult:
        thread_id = getattr(self.run, "thread_id", None)
        searcher = getattr(self.service.thread_context_provider, "search", None)
        if thread_id is None or searcher is None:
            return ToolResult.failure(
                "UNKNOWN_TOOL", "The requested tool is not published for this agent."
            )
        query = arguments.get("query")
        limit = arguments.get("limit", MAX_SEARCH_RESULTS)
        if not isinstance(query, str) or not query.strip():
            return ToolResult.failure("TOOL_ARGUMENT_INVALID", "The tool arguments are invalid.")
        if isinstance(limit, bool) or not isinstance(limit, int):
            return ToolResult.failure("TOOL_ARGUMENT_INVALID", "The tool arguments are invalid.")
        limit = max(1, min(limit, MAX_SEARCH_RESULTS))
        started = time.perf_counter()
        try:
            hits = await searcher(
                workspace_id=workspace_id,
                thread_id=thread_id,
                before_run_id=self.run.id,
                query=query,
                limit=limit,
            )
        except SQLAlchemyError:
            logger.warning("thread_history_search_failed", exc_info=True)
            return ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")
        # An empty result is a success, not an error. "I looked and it is not
        # there" is an answer the model can act on; a failure is one it retries.
        return ToolResult.success(
            {
                "query": query,
                "match_count": len(hits),
                "turns": [
                    {
                        "sequence": hit.sequence,
                        "user_input": hit.user_input,
                        "final_output": hit.final_output,
                        "matched_terms": list(hit.matched_terms),
                    }
                    for hit in hits
                ],
            },
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
        )
