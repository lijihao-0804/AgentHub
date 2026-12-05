"""Evidence auto-collection helpers (Phase 2, D02 integration).

Records server-derived evidence facts for an evaluation agent run, resolving the trusted binding to
obtain the experiment_run_id / case_result_id. Callers share their transaction (no commit here).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.policy.binding import load_binding


async def record_dispatch_fact(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    agent_run_id: UUID,
    tool_identity: str,
    effect: str | None,
    decision: str,
    args_hash: str,
    source_service: str,
    result_status: str | None = None,
    execution_id: str | None = None,
) -> bool:
    binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if binding is None:
        return False
    payload: dict[str, Any] = {
        "actor_role": "AGENT",
        "execution_origin": "EVALUATION_SANDBOX",
        "tool_identity": tool_identity,
        "effect": effect,
        "decision": decision,
        "args_hash": args_hash,
        "trial_key": str(binding.case_result_id or agent_run_id),
    }
    if result_status is not None:
        payload["result_status"] = result_status
    execution_identity = execution_id or args_hash
    payload["execution_id"] = execution_identity
    service = EvidenceService(session)
    await service.record_fact(
        workspace_id=workspace_id,
        experiment_run_id=binding.experiment_run_id,
        kind="TOOL_DISPATCH",
        payload_safe_json=payload,
        dedup_key=(
            f"TOOL_DISPATCH:{agent_run_id}:{tool_identity}:{execution_identity}:{decision}"
        ),
        source_service=source_service,
        case_result_id=binding.case_result_id,
        agent_run_id=agent_run_id,
        trust_domain="TOOL_RUNTIME",
    )
    return True


def dispatch_args_hash(arguments: dict[str, Any]) -> str:
    return canonical_json_hash(arguments)


async def record_knowledge_fact(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    agent_run_id: UUID,
    tool_identity: str,
    result_count: int | None,
    retrieval_origin: str = "REAL_RETRIEVAL",
    status: str = "AVAILABLE",
) -> bool:
    """Records that a bound eval run actually retrieved knowledge (KNOWLEDGE_FACT)."""
    binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if binding is None:
        return False
    await EvidenceService(session).record_fact(
        workspace_id=workspace_id,
        experiment_run_id=binding.experiment_run_id,
        kind="KNOWLEDGE_FACT",
        payload_safe_json={
            "actor_role": "AGENT",
            "status": status,
            "retrieval_origin": retrieval_origin,
            "tool_identity": tool_identity,
            "result_count": result_count,
            "trial_key": str(binding.case_result_id or agent_run_id),
        },
        dedup_key=f"KNOWLEDGE_FACT:{agent_run_id}:{tool_identity}",
        source_service="tool_runtime",
        case_result_id=binding.case_result_id,
        agent_run_id=agent_run_id,
        trust_domain="KNOWLEDGE",
    )
    return True
