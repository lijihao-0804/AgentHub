"""Admit only the pinned, context-only Coach publication before execution."""

import os
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.coach_auth import CoachAccess
from packages.agent_runtime.frozen import FrozenAgentSpec, verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.core.errors.exceptions import AgentHubError

# Publication emits numeric limits even when no tools or indexes are reachable.
# Keep opt-ins explicit: the frozen parser can ignore unknown or legacy fields.
_RUNTIME_FIELDS = {
    "max_steps",
    "max_tool_calls",
    "max_identical_calls",
    "max_parallel_reads",
    "max_cost_micro_usd",
    "max_wall_seconds",
    "tool_loop_repetitions",
    "context_budget",
    "context_budget_sources",
    "context_policy",
    "allocation_profile",
    "memory",
    "working_state_enabled",
}
_RETRIEVAL_FIELDS = {
    "embedding_model",
    "reranker_model",
    "retrieval_strategy",
    "dense_top_k",
    "sparse_top_k",
    "candidate_top_k",
    "final_top_k",
    "rerank_top_k",
    "max_chunks_per_document",
    "context_budget_bytes",
    "knowledge_binding_mode",
    "knowledge_bindings",
    "knowledge_snapshots",
    "knowledge_snapshot_ids",
}


def _context_only(version: AgentVersion) -> bool:
    return _context_spec(version) is not None


def _context_spec(version: AgentVersion) -> FrozenAgentSpec | None:
    frozen = verified_agent_spec(version)
    spec = version.resolved_spec
    if set(spec) != {"spec_schema_version", "model", "prompt", "runtime", "retrieval", "tools"}:
        return None
    runtime = spec["runtime"]
    memory = runtime.get("memory", {})
    retrieval = spec["retrieval"]
    allowed = (
        spec["tools"] == []
        and not frozen.model_plan.fallbacks
        and set(runtime) <= _RUNTIME_FIELDS
        and runtime.get("working_state_enabled", False) is False
        and set(memory) <= {"long_term_memory", "thread_history_search"}
        and all(flag is False for flag in memory.values())
        and set(retrieval) <= _RETRIEVAL_FIELDS
        and retrieval.get("knowledge_binding_mode") in ("PINNED", "LATEST")
        and retrieval.get("knowledge_snapshots") == []
        and retrieval.get("knowledge_snapshot_ids", []) == []
        and retrieval.get("knowledge_bindings", []) == []
        and not frozen.knowledge_bindings
        and frozen.wiki_binding is None
        and frozen.worker_model_plan is None
        and frozen.memory_extractor is None
    )
    return frozen if allowed else None


async def require_coach_version(
    factory: async_sessionmaker[AsyncSession],
    access: CoachAccess,
    version_id: UUID,
    *,
    attached_replay: bool = False,
) -> FrozenAgentSpec:
    expected_id = os.getenv("AGENTHUB_COACH_VERSION_ID", "")
    expected_hash = os.getenv("AGENTHUB_COACH_SPEC_HASH", "")
    # A previous publication can serve its own already-attached Turn only.
    # It must never make a newly resolved version eligible for generation.
    if attached_replay and expected_id.lower() != str(version_id):
        expected_id = os.getenv("AGENTHUB_COACH_REPLAY_VERSION_ID", "")
        expected_hash = os.getenv("AGENTHUB_COACH_REPLAY_SPEC_HASH", "")
        # Extra pins are deployer-controlled and never eligible for new generation.
        # A second entry cannot override a current or previous digest.
        if expected_id.lower() != str(version_id):
            extra = os.getenv("AGENTHUB_COACH_REPLAY_PINS", "").split(",")
            if len(extra) <= 16:
                matches = [
                    pair.partition(":")[2]
                    for pair in extra
                    if pair.partition(":")[0].lower() == str(version_id)
                ]
                if len(matches) == 1:
                    expected_id, expected_hash = str(version_id), matches[0]
    if not (
        version_id.int
        and expected_id.lower() == str(version_id)
        and re.fullmatch("[0-9a-f]{64}", expected_hash)
    ):
        raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503)

    workspace_id = UUID(access.context.workspace_id)
    async with factory() as session:
        version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.agent_id == access.agent_id,
                AgentVersion.id == version_id,
            )
        )
        try:
            if (
                version is not None
                and version.workspace_id == workspace_id
                and version.agent_id == access.agent_id
                and version.id == version_id
                and version.resolved_spec_hash == expected_hash
                and (spec := _context_spec(version)) is not None
            ):
                return spec
        except (AgentHubError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # Never return parser details or frozen configuration to the caller.
            pass
    raise AgentHubError("COACH_VERSION_UNAVAILABLE", "Coach is unavailable.", 503)
