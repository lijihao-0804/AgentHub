"""Run-bound thread history, evidence verification and frozen memory reads."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import exists, select, tuple_, update
from sqlalchemy.exc import SQLAlchemyError

from packages.agent_runtime.context.default_history import (
    DEFAULT_SOURCES,
    add_sources,
    inherit_sources,
)
from packages.agent_runtime.context.history_authorization import (
    require_owned_sources,
    verify_frozen_messages,
    verify_history_results,
    verify_legacy_messages,
    verify_memory_message,
)
from packages.agent_runtime.context.history_runtime import legacy_turn_messages
from packages.agent_runtime.context.indirect_history import indirect_sources
from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.frozen import FrozenAgentSpec, parse_frozen_agent_spec
from packages.agent_runtime.history_checkpoint import verify_history_checkpoint_binding
from packages.agent_runtime.history_evidence import (
    history_snapshot_index,
    validate_history_evidence,
)
from packages.agent_runtime.memory_tools import (
    MAX_SEARCH_RESULTS,
    THREAD_HISTORY_SEARCH,
    is_thread_history_search,
)
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.runtime_projection import AgentRunState, _is_uuid, _memory_message
from packages.agent_runtime.tool_artifacts import READERS, RunToolArtifacts
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_offloaded_slice
from packages.agent_runtime.wiki_history_evidence import validate_wiki_history_evidence
from packages.agent_runtime.work_layer import (
    HISTORY_SOURCE_MAX_TURNS,
    PLAIN_TEXT_PREFIX_V1,
    ThreadConversation,
    ThreadHistorySourceIncompleteError,
    ThreadHistorySourceIntegrityError,
    ThreadHistorySourceManifest,
    ThreadTurnContext,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.evidence_plan import model_evidence_locator
from packages.knowledge.models import (
    Document,
    DocumentChunk,
    DocumentRevision,
    KnowledgeSnapshotItem,
    RevisionIngestionStatus,
    RevisionLifecycleStatus,
)
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.memory.contracts import (
    MAX_INJECTED_MEMORIES,
    MemorySnapshotIntegrityError,
    SelectedMemory,
    memory_content_hash,
)
from packages.memory.selection_policy import (
    HYBRID_POLICY_V1,
    MEMORY_SELECTION_LIMITATION_CODES,
    SUPPORTED_MEMORY_SELECTION_POLICIES,
    InvalidMemorySelectionPolicy,
    apply_memory_selection_policy,
)
from packages.model_gateway.contracts import ModelMessage
from packages.tools.contracts import ToolResult
from packages.wiki.models import WikiSourceRevocation

logger = logging.getLogger(__name__)


class _RuntimeGraphHistoryMixin:
    async def _recheck_model_context(self, state):
        """Reauthorize each dispatch, including an overflow retry, without reselection."""
        runtime = state["runtime"]
        deterministic = (
            runtime.get("history_policy") == "deterministic_history_v1"
            and getattr(self.run, "thread_id", None) is not None
        )
        count = state.get("history_message_count", 0)
        memory_count = state.get("memory_message_count", 0)
        # PREPARE writes two invariant prompts and exactly one current task.
        # An old count must not turn a memory into an extra system prompt or
        # an earlier question into a second mandatory current task.
        messages = state.get("messages", ())
        if len(messages) >= 2 and messages[0].role == messages[1].role == "system":
            tail = messages[2 + count + memory_count :]
            if (
                count < 0
                or memory_count not in (0, 1)
                or not tail
                or tail[0].role != "user"
                or any(message.role in ("user", "system") for message in tail[1:])
            ):
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "The context layout changed.", 422
                )
        searched = state.get("history_search_run_ids", ())
        evaluation = getattr(self.context, "execution_origin", None) == "EVALUATION"
        if getattr(self.run, "is_evaluation", False) and not evaluation:
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        turn_registry = state.get("turn_evidence_registry", {})
        # Default history retains a superset of raw references, not a transcript.
        # A blocked entry (e.g. Wiki) is a non-replay marker, not a list of refs.
        if not isinstance(turn_registry, Mapping) or not isinstance(
            turn_registry.get(DEFAULT_SOURCES, {}), Mapping
        ):
            raise AgentHubError("AGENT_HISTORY_SNAPSHOT_INVALID", "Invalid evidence registry.", 422)
        default_refs = turn_registry.get(DEFAULT_SOURCES, {}).get("refs")
        needs_refresh = (
            evaluation or deterministic or count or memory_count or searched or default_refs
        )
        if needs_refresh and (
            state.get("run_id", str(self.run.id)) != str(self.run.id)
            or state.get("agent_version_id", str(self.run.agent_version_id))
            != str(self.run.agent_version_id)
        ):
            raise AgentHubError("FORBIDDEN", "The context belongs to another run.", 403)
        await self._recheck_history_results(state, searched, 2 + count + memory_count)
        if not needs_refresh:
            return
        workspace_id = self.run.workspace_id
        refresh = getattr(self.service, "_authoritative_run_context", None)
        if evaluation and not callable(refresh):
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        if refresh is not None:
            current = await refresh(self.context, self.run)
            if evaluation and getattr(current, "execution_origin", None) != "EVALUATION":
                raise AgentHubError(
                    "EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409
                )
            if (
                current.user_id != self.context.user_id
                or str(current.workspace_id) != str(workspace_id)
                or not self.context.permissions.issubset(current.permissions)
                or state.get("summary_revision_binding") is not None
                and current.permissions != self.context.permissions
            ):
                raise AgentHubError("FORBIDDEN", "The run's history permissions changed.", 403)
        if memory_count:
            await self._recheck_memory(state, workspace_id)
        if deterministic:
            await self._verify_history_checkpoint_binding(state, workspace_id=workspace_id)
        # The current turn is not in frozen history yet. Recheck its original
        # direct reads even if admission evicted the tool message.
        transcript = tuple(state.get("turn_transcript", ()))
        has_read = any(
            message.role == "tool" and message.name in RAG_EVIDENCE_TOOL_IDENTITIES
            for message in transcript
        )
        if default_refs or (deterministic and (turn_registry or has_read)):
            current_turn = ThreadTurnContext(
                user_input="",
                final_output="",
                messages=transcript,
                evidence_registry=turn_registry,
                source_knowledge_snapshots=tuple(self.run.effective_knowledge_snapshots),
                source_wiki_publications=tuple(self.run.effective_wiki_publications),
            )
            await self._history_evidence_registry(
                ThreadConversation(turns=(current_turn,)),
                workspace_id=workspace_id,
                follow_links=False,
                current_read=True,
            )
        if deterministic:
            history = await self._frozen_thread_history(
                workspace_id,
                summary_source_policy=(
                    PLAIN_TEXT_PREFIX_V1
                    if runtime.get("summary_policy", {}).get("enabled") is True
                    else None
                ),
            )
            expected = await self._history_evidence_registry(history, workspace_id=workspace_id)
            actual = state.get("rag_evidence_registry", {})
            if any(actual.get(key) != value for key, value in expected.items()):
                raise AgentHubError(
                    "AGENT_HISTORY_SNAPSHOT_INVALID", "The frozen evidence registry changed.", 422
                )
            if state.get("summary_revision_binding") is not None:
                await self._revalidate_summary_revision(state)
            else:
                verify_frozen_messages(state, history)
        elif count:
            ids = []
            messages, _ = await self._thread_history(workspace_id, source_ids=ids)
            retained = verify_legacy_messages(state, messages, ids)
            await require_owned_sources(self.service.session_factory, self.run, retained)
        if searched:
            allowed = await self._authorized_source_ids(searched, workspace_id=workspace_id)
            if allowed != set(searched):
                raise AgentHubError("FORBIDDEN", "Thread search evidence is unavailable.", 403)

    async def _recheck_history_results(self, state, searched, start):
        """Also inspect old checkpoints without private source IDs."""
        readers = {
            name
            for name in READERS
            if name in state.get("tool_definitions", {}) and self._is_artifact_reader(state, name)
        }
        search = is_thread_history_search(
            state.get("tool_definitions", {}).get(THREAD_HISTORY_SEARCH)
        )
        sources = {}
        if searched:
            self._history_actor(self.run.workspace_id, state, artifacts=False)
            sources = await require_owned_sources(
                self.service.session_factory, self.run, searched, with_text=True
            )
        if search or readers:
            artifacts = verify_history_results(
                state["messages"][start:],
                THREAD_HISTORY_SEARCH if search else None,
                readers,
                sources,
                state.get("history_result_proofs", {}),
            )
            if artifacts:
                self._history_actor(self.run.workspace_id, state, artifacts=True)

    async def _recheck_memory(self, state, workspace_id):
        snapshot = self.run.effective_memory_snapshot
        async with self.service.session_factory() as session:
            version = await session.scalar(
                select(AgentVersion)
                .join(AgentRun, AgentRun.agent_version_id == AgentVersion.id)
                .where(
                    AgentVersion.workspace_id == workspace_id,
                    AgentVersion.id == self.run.agent_version_id,
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id == self.run.id,
                    AgentRun.created_by == self.run.created_by,
                    AgentRun.effective_memory_snapshot == snapshot,
                )
            )
        if (
            state["memory_message_count"] != 1
            or not isinstance(snapshot, Mapping)
            or "selected_at" not in snapshot
            or version is None
            or canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash
            or self.run.resolved_spec_hash not in (None, version.resolved_spec_hash)
        ):
            raise AgentHubError(
                "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR", "Memory binding changed.", 422
            )
        spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace_id)
        messages, _ = await self._memories(
            spec, workspace_id=workspace_id, agent_id=version.agent_id
        )
        index = 2 + state.get("history_message_count", 0)
        if not messages or index >= len(state["messages"]):
            raise AgentHubError("FORBIDDEN", "Memory is no longer available.", 403)
        verify_memory_message(state["messages"][index], messages[0])

    def _require_history_owner(self, workspace_id):
        actor = getattr(self.run, "created_by", None)
        if (
            not isinstance(actor, UUID)
            or str(actor) != str(getattr(self.context, "user_id", None))
            or self.run.workspace_id != workspace_id
            or str(workspace_id) != str(self.context.workspace_id)
            or not isinstance(self.run.thread_id, UUID)
            or "agent_run" not in self.context.permissions
        ):
            raise AgentHubError("FORBIDDEN", "Thread history is not authorized.", 403)
        return actor

    async def _authorized_source_ids(self, run_ids, *, workspace_id, dependencies=None):
        """A missing proof row differs from an explicitly unmarked legacy turn."""
        self._require_history_owner(workspace_id)
        provider = self.service.thread_context_provider
        load = getattr(provider, "model_evidence_sources", None)
        factory = getattr(self.service, "session_factory", None)
        if not run_ids:
            return set()
        if load is None or factory is None:
            # No proof provider is different from a proven plain legacy turn.
            return set()
        async with factory() as session:
            sources = await load(
                session,
                workspace_id=workspace_id,
                thread_id=self.run.thread_id,
                run_ids=run_ids,
            )
        allowed = set()
        for run_id in run_ids:
            if run_id not in sources or run_id == self.run.id:
                continue
            source = sources[run_id]
            if source is not None:
                if source.run_id != run_id:
                    continue
                try:
                    inherited = {}
                    await self._history_evidence_registry(
                        ThreadConversation(turns=(source,)),
                        workspace_id=workspace_id,
                        dependencies=inherited if dependencies is not None else None,
                    )
                    if dependencies is not None:
                        inherit_sources(dependencies, inherited)
                except AgentHubError:
                    # Omit the whole pair, including artifacts and match metadata.
                    continue
            allowed.add(run_id)
        return allowed

    async def _authorized_history_turns(self, turns, *, workspace_id, dependencies=None):
        allowed = await self._authorized_source_ids(
            [turn.run_id for turn in turns if isinstance(turn.run_id, UUID)],
            workspace_id=workspace_id,
            dependencies=dependencies,
        )
        return tuple(turn for turn in turns if turn.run_id in allowed)

    async def _thread_history(
        self, workspace_id: UUID, *, source_ids: list[UUID] | None = None, dependencies=None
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
        self._require_history_owner(workspace_id)
        max_turns = self.service.thread_context_max_turns
        conversation = await provider.conversation(
            workspace_id=workspace_id,
            thread_id=thread_id,
            before_run_id=self.run.id,
            max_turns=max_turns,
        )
        messages: list[ModelMessage] = []
        turns = await self._authorized_history_turns(
            conversation.turns, workspace_id=workspace_id, dependencies=dependencies
        )
        for turn in turns:
            messages.extend(legacy_turn_messages(turn))
            if source_ids is not None:
                source_ids.append(turn.run_id)
        metadata = {
            "thread_id": str(thread_id),
            "turns_available": conversation.turns_available,
            "turns_included": len(turns),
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
        scope = memory_config.get("scope", "AGENT")
        actor = getattr(self.run, "created_by", None)
        if (
            scope not in ("AGENT", "USER")
            or self.run.workspace_id != workspace_id
            or str(workspace_id) != str(self.context.workspace_id)
            or not isinstance(actor, UUID)
            or str(actor) != str(self.context.user_id)
            or "agent_run" not in self.context.permissions
        ):
            raise AgentHubError("AGENT_RUN_FORBIDDEN", "Memory access is forbidden.", 403)
        private = scope == "USER"
        owner_user_id = actor if private else None
        # Only published scope keys may activate conditional notes. Never
        # derive tags from the query, tool output or mutable checkpoint state.
        tags = memory_config.get("active_scope_tags", ())
        if not isinstance(tags, (list, tuple)) or any(
            not isinstance(tag, str) or not tag.strip() for tag in tags
        ):
            raise AgentHubError("INVALID_MEMORY_SCOPE", "Invalid frozen memory scope.", 422)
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
        snapshot = getattr(self.run, "effective_memory_snapshot", {})
        if not isinstance(snapshot, Mapping) or (snapshot and "selected_at" not in snapshot):
            raise AgentHubError(
                "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                "The frozen memory snapshot is invalid.",
                422,
            )
        frozen = "selected_at" in snapshot
        if frozen:
            raw_ids = snapshot.get("memory_ids")
            if not isinstance(raw_ids, list):
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot is invalid.",
                    422,
                )
            hashed = "memory_content_hashes" in snapshot
            if any(not _is_uuid(value) for value in raw_ids):
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot contains an invalid memory id.",
                    422,
                )
            memory_ids = tuple(UUID(value) for value in raw_ids)
            memory_hashes = snapshot.get("memory_content_hashes")
            if hashed and not isinstance(memory_hashes, Mapping):
                raise AgentHubError(
                    "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR",
                    "The frozen memory snapshot hashes are invalid.",
                    422,
                )
            try:
                selected = await selector.load(
                    workspace_id=workspace_id,
                    memory_ids=memory_ids,
                    agent_id=agent_id,
                    owner_user_id=owner_user_id,
                    include_shared_constraints=True,
                    memory_content_hashes=dict(memory_hashes) if hashed else None,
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
                active_scope_tags=tuple(tags),
                include_shared_constraints=True,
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
                "semantic_relevance": (
                    not frozen
                    and selection_policy == HYBRID_POLICY_V1
                    and any(item.semantic_match for item in selected)
                ),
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
        self._require_history_owner(workspace_id)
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
            if conversation.source_manifest != frozen:
                raise ThreadHistorySourceIntegrityError("History replay changed the manifest")
            if conversation.turns:
                await require_owned_sources(
                    self.service.session_factory, self.run, [t.run_id for t in conversation.turns]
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

    async def _history_evidence_registry(
        self,
        conversation,
        *,
        workspace_id: UUID,
        follow_links: bool = True,
        dependencies=None,
        current_read: bool = False,
    ):
        """Reauthorize compact historical evidence against the current Run binding."""
        if follow_links:
            linked = await indirect_sources(
                self.service, self.context, self.run, conversation.turns
            )
            if linked:
                await self._history_evidence_registry(
                    ThreadConversation(turns=linked),
                    workspace_id=workspace_id,
                    follow_links=False,
                    dependencies=dependencies,
                )
        merged: dict[str, dict[str, Any]] = {}
        current_bindings = getattr(self.run, "effective_knowledge_snapshots", None) or []
        current_wiki = getattr(self.run, "effective_wiki_publications", None) or []
        # This cache lives only for this call. Permission and source ACL proof
        # must be rebuilt whenever history validation is entered.
        wiki_publication_cache: dict[tuple[UUID, UUID, UUID, str], Any] = {}
        validated_pairs: dict[tuple[str, str], str] = {}
        checks: dict[tuple[UUID, UUID, UUID, str], list[Mapping]] = {}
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
            authorization_only = DEFAULT_SOURCES in registry
            if authorization_only:
                if turn.messages or not {"knowledge_run", "tool_run"} <= self.context.permissions:
                    raise AgentHubError("FORBIDDEN", "Historical evidence is not authorized.", 403)
                # Persisted dependencies are sealed by the thread adapter.
                # Live ones were collected before admission. Neither is a citation.
                proof = registry[DEFAULT_SOURCES]
                refs = proof.get("refs") if isinstance(proof, Mapping) else None
                if (
                    set(registry) != {DEFAULT_SOURCES}
                    or not isinstance(refs, list)
                    or not refs
                    or proof.keys() - {"refs", "digest"}
                ):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Invalid history dependencies.", 422
                    )
                entries = ({"reference": ref} for ref in refs)
            elif rag_calls:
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
            source_index = history_snapshot_index(turn.source_knowledge_snapshots)
            current_index = history_snapshot_index(current_bindings)
            if not authorization_only:
                entries = registry.values()
            for entry in entries:
                if not isinstance(entry, Mapping):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence is invalid.", 422
                    )
                ref, record = entry.get("reference"), entry.get("record")
                if not isinstance(ref, Mapping) or (
                    not authorization_only and not isinstance(record, Mapping)
                ):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical evidence is invalid.", 422
                    )
                if not authorization_only and record.get("origin") == "WIKI_DERIVED":
                    if dependencies is not None:
                        dependencies[DEFAULT_SOURCES] = {"blocked": True}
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

                source_hash = source_index.get((kb, snapshot))
                current_hash = current_index.get((kb, snapshot))
                if not isinstance(source_hash, str) or source_hash != current_hash:
                    raise AgentHubError(
                        "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                        "Historical evidence is outside the current snapshot.",
                        422,
                    )
                validated_pairs[(kb, snapshot)] = source_hash
                key = (UUID(kb), UUID(snapshot), UUID(revision), chunk)
                records = checks.setdefault(key, [])
                if not authorization_only:
                    records.append(record)
                if dependencies is not None:
                    add_sources(dependencies, [ref])
            if not authorization_only:
                merged.update(registry)
        if not merged and not checks:
            return merged
        async with self.service.session_factory() as session:
            # The graph holds a detached Run. A checkpoint must not keep using
            # its old bindings after the authoritative row has changed.
            if getattr(self.run, "id", None) is not None:
                bound = await session.scalar(
                    select(AgentRun.id).where(
                        AgentRun.workspace_id == workspace_id,
                        AgentRun.id == self.run.id,
                        AgentRun.thread_id == self.run.thread_id,
                        AgentRun.created_by == self.run.created_by,
                        AgentRun.agent_version_id == self.run.agent_version_id,
                        AgentRun.effective_knowledge_snapshots == current_bindings,
                        AgentRun.effective_wiki_publications == current_wiki,
                    )
                )
                if bound is None:
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "Historical binding changed.", 422
                    )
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
            pending = sorted(checks, key=lambda item: tuple(map(str, item)))
            found: set[tuple[Any, ...]] = set()
            for start in range(0, len(pending), 200):
                batch = pending[start : start + 200]
                # A document can be superseded without changing its revision
                # or the membership hash of the frozen snapshot.
                metadata = (
                    (Document.name, Document.effective_date, Document.superseded_by_document_id)
                    if any(
                        record.keys() & {"document_name", "effective_date", "superseded"}
                        for key in batch
                        for record in checks[key]
                    )
                    else ()
                )
                unavailable = exists().where(
                    WikiSourceRevocation.workspace_id == DocumentChunk.workspace_id,
                    WikiSourceRevocation.knowledge_base_id == DocumentChunk.knowledge_base_id,
                    WikiSourceRevocation.document_revision_id == DocumentChunk.document_revision_id,
                )
                if not metadata:
                    unavailable = unavailable | Document.superseded_by_document_id.is_not(None)
                rows = await session.execute(
                    select(
                        DocumentChunk.knowledge_base_id,
                        KnowledgeSnapshotItem.snapshot_id,
                        DocumentChunk.document_revision_id,
                        DocumentChunk.chunk_id,
                        DocumentChunk.document_id,
                        DocumentChunk.text,
                        DocumentRevision.lifecycle_status,
                        unavailable,
                        DocumentChunk.locator,
                        *metadata,
                    )
                    .select_from(DocumentChunk)
                    .join(
                        KnowledgeSnapshotItem,
                        (KnowledgeSnapshotItem.workspace_id == DocumentChunk.workspace_id)
                        & (KnowledgeSnapshotItem.document_id == DocumentChunk.document_id)
                        & (
                            KnowledgeSnapshotItem.knowledge_base_id
                            == DocumentChunk.knowledge_base_id
                        )
                        & (
                            KnowledgeSnapshotItem.document_revision_id
                            == DocumentChunk.document_revision_id
                        ),
                    )
                    .join(
                        DocumentRevision,
                        (DocumentRevision.workspace_id == DocumentChunk.workspace_id)
                        & (DocumentRevision.knowledge_base_id == DocumentChunk.knowledge_base_id)
                        & (DocumentRevision.document_id == DocumentChunk.document_id)
                        & (DocumentRevision.id == DocumentChunk.document_revision_id),
                    )
                    .join(
                        Document,
                        (Document.workspace_id == DocumentChunk.workspace_id)
                        & (Document.knowledge_base_id == DocumentChunk.knowledge_base_id)
                        & (Document.id == DocumentChunk.document_id),
                    )
                    .where(
                        DocumentChunk.workspace_id == workspace_id,
                        DocumentRevision.ingestion_status == RevisionIngestionStatus.READY,
                        tuple_(
                            DocumentChunk.knowledge_base_id,
                            KnowledgeSnapshotItem.snapshot_id,
                            DocumentChunk.document_revision_id,
                            DocumentChunk.chunk_id,
                        ).in_(batch),
                    )
                )
                for row in rows:
                    key = tuple(row[:4])
                    document_id, text, lifecycle, revoked, locator = row[4:9]
                    # A new READY revision retires the previous one. A current
                    # tool read of a pinned snapshot may still use it after the
                    # run, digest and membership checks above. History cannot.
                    pinned_read = current_read and lifecycle == RevisionLifecycleStatus.RETIRED
                    if revoked or (lifecycle != RevisionLifecycleStatus.ACTIVE and not pinned_read):
                        raise AgentHubError("FORBIDDEN", "Historical source is unavailable.", 403)
                    if metadata:
                        name, effective_date, successor = row[9:]
                        date = effective_date.isoformat() if effective_date else None
                        if (not checks[key] and successor is not None) or any(
                            record.get("document_name") not in (None, name)
                            or record.get("effective_date", date) != date
                            or record.get("superseded", False) is not (successor is not None)
                            for record in checks[key]
                        ):
                            continue
                    if not checks[key]:
                        # Sealed dependencies have no historical snippet to restore.
                        found.add(key)
                        continue
                    # A legacy pair alone cannot establish that the stored
                    # snippet actually came from the referenced document.
                    try:
                        source_position = model_evidence_locator(locator)
                    except (TypeError, ValueError):
                        continue
                    if all(
                        record.get("document_id", str(document_id)) == str(document_id)
                        and record["snippet"] in text
                        and (
                            "locator" not in record
                            or model_evidence_locator(record["locator"]) == source_position
                        )
                        for record in checks[key]
                    ):
                        found.add(key)
            if found != checks.keys():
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

    def _history_actor(self, workspace_id, state, *, artifacts):
        permissions = getattr(self.context, "permissions", ()) or ()
        actor = self._require_history_owner(workspace_id)
        if (
            state.get("run_id") != str(self.run.id)
            or state.get("agent_version_id") != str(self.run.agent_version_id)
            or "workspace_read" not in permissions
            or state.get("runtime", {}).get("memory", {}).get("thread_history_search") is not True
            or not is_thread_history_search(
                state.get("tool_definitions", {}).get(THREAD_HISTORY_SEARCH)
            )
            or (
                artifacts
                and (
                    "tool_run" not in permissions
                    or not self._is_artifact_reader(state, READ_ARTIFACT)
                    or state["runtime"].get("tool_output_offload", {}).get("enabled") is not True
                )
            )
        ):
            raise AgentHubError("FORBIDDEN", "Thread history is not authorized.", 403)
        return actor

    async def _history_manifests(self, hit, state):
        """Only attest CE-01 entries in the selected run's own checkpoint."""
        if hit.agent_version_id != self.run.agent_version_id or hit.run_id == self.run.id:
            return {}
        adapter = self.service.checkpoint_adapter
        config = adapter.config_for_run(self.run.workspace_id, hit.run_id)
        async with adapter.checkpointer() as saver:
            saved = await saver.aget_tuple(config)
        if saved is None:
            return {}
        identity = saved.config["configurable"]
        channels = saved.checkpoint["channel_values"]
        if (
            identity.get("thread_id") != config["configurable"]["thread_id"]
            or identity.get("checkpoint_ns") != ""
            or channels.get("run_id") != str(hit.run_id)
            or channels.get("agent_version_id") != str(hit.agent_version_id)
        ):
            return {}
        entries = {}
        for ref, entry in channels.get("offloaded_tool_outputs", {}).items():
            if not isinstance(entry, Mapping) or set(entry) != {"digest", "size", "tool", "format"}:
                continue
            name, digest = entry["tool"], entry["digest"]
            if (
                not isinstance(name, str)
                or name not in state["tool_definitions"]
                or name in RAG_EVIDENCE_TOOL_IDENTITIES
                or entry["format"] not in ("text", "json")
                or not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or type(entry["size"]) is not int
                or entry["size"] < 0
            ):
                continue
            binding = json.dumps(
                [
                    self.run.workspace_id.hex,
                    hit.run_id.hex,
                    name,
                    entry["format"] == "text",
                    digest,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if ref == "art-" + hashlib.sha256(binding.encode()).hexdigest()[:32]:
                entries[f"history-{hit.sequence}-{ref}"] = entry
        return entries

    async def _read_scoped_artifact(self, state, arguments, *, budget, source_ids=None):
        ref = arguments.get("artifact_ref")
        if not isinstance(ref, str) or not ref.strip().startswith("history-"):
            return await self._tool_artifacts().read(
                state.get("offloaded_tool_outputs", {}), arguments, budget=budget
            )
        actor = self._history_actor(self.run.workspace_id, state, artifacts=True)
        match = re.fullmatch(r"history-([1-9][0-9]{0,9})-art-[0-9a-f]{32}", ref.strip())
        if match:
            index = int(match[1])
            hits = await self.service.thread_context_provider.search(
                workspace_id=self.run.workspace_id,
                thread_id=self.run.thread_id,
                before_run_id=self.run.id,
                actor_id=actor,
                query="",
                limit=1,
                turn_index_start=index,
                turn_index_end=index,
            )
            hits = await self._authorized_history_turns(hits, workspace_id=self.run.workspace_id)
            if len(hits) == 1 and hits[0].sequence == index:
                entries = await self._history_manifests(hits[0], state)
                if source_ids is not None and ref.strip() in entries:
                    source_ids.append(hits[0].run_id)
                return await RunToolArtifacts(
                    self.service.tool_artifact_store, self.run.workspace_id, hits[0].run_id
                ).read(entries, arguments, budget=budget)
        return read_offloaded_slice({}, arguments)

    async def _search_thread_history(
        self,
        arguments: Mapping[str, Any],
        *,
        workspace_id: UUID,
        state: AgentRunState,
        source_ids: list[UUID] | None = None,
        dependencies=None,
    ) -> ToolResult:
        thread_id = getattr(self.run, "thread_id", None)
        searcher = getattr(self.service.thread_context_provider, "search", None)
        if thread_id is None or searcher is None:
            return ToolResult.failure(
                "UNKNOWN_TOOL", "The requested tool is not published for this agent."
            )
        query = arguments.get("query", "")
        limit = arguments.get("limit", MAX_SEARCH_RESULTS)
        mode = arguments.get("mode", "auto")
        include = arguments.get("include_tool_results", False)
        bounds = {k: arguments[k] for k in ("turn_index_start", "turn_index_end") if k in arguments}
        if (
            arguments.keys() - {"query", "limit", "mode", "include_tool_results", *bounds}
            or not isinstance(query, str)
            or len(query) > 200
            or (not query.strip() and ("query" in arguments or not bounds))
            or type(limit) is not int
            or type(include) is not bool
            or mode not in ("auto", "keyword", "hybrid")
            or any(type(v) is not int or not 1 <= v <= 2147483647 for v in bounds.values())
            or bounds.get("turn_index_start", 1) > bounds.get("turn_index_end", 2147483647)
        ):
            return ToolResult.failure("TOOL_ARGUMENT_INVALID", "The tool arguments are invalid.")
        started = time.perf_counter()
        try:
            actor = self._history_actor(workspace_id, state, artifacts=include)
            hits = await searcher(
                workspace_id=workspace_id,
                thread_id=thread_id,
                before_run_id=self.run.id,
                actor_id=actor,
                query=query,
                limit=max(1, min(limit, MAX_SEARCH_RESULTS)),
                mode=mode,
                **bounds,
            )
            turns = []
            for hit in await self._authorized_history_turns(
                hits, workspace_id=workspace_id, dependencies=dependencies
            ):
                turn = {
                    "sequence": hit.sequence,
                    "user_input": hit.user_input,
                    "final_output": hit.final_output,
                    "matched_terms": list(hit.matched_terms),
                }
                if bounds or include or "mode" in arguments:
                    turn["turn_index"] = hit.sequence
                if include:
                    manifests = await self._history_manifests(hit, state)
                    turn["tool_results"] = [
                        {"artifact_ref": ref, "tool": entry["tool"], "size_bytes": entry["size"]}
                        for ref, entry in manifests.items()
                    ]
                turns.append(turn)
                if source_ids is not None:
                    source_ids.append(hit.run_id)
        except AgentHubError as error:
            return ToolResult.failure(error.code, error.message)
        except SQLAlchemyError:
            logger.warning("thread_history_search_failed")
            return ToolResult.failure("TOOL_EXECUTION_FAILED", "The tool execution failed.")
        return ToolResult.success(
            {"query": query, "match_count": len(turns), "turns": turns},
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
        )
