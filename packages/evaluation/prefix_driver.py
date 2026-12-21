"""Trajectory-prefix regression driver (E1).

Freezes the conversation, observations, memory, and state right before a
decision point and evaluates ONLY the next proposed action without executing
side-effecting tools.  Observations remain privacy-preserving: only structured
action labels, evidence references, hashes, and billing/timing metadata are
persisted.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.execution import CaseExecutionObservation, PreparedCaseExecution
from packages.evaluation.model_config import (
    EvaluationTaskKind,
    EvaluationTaskPolicy,
    apply_task_policy,
    resolve_task_policy,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.observations import observation_identity
from packages.model_gateway.contracts import (
    CapabilityRequirements,
    ModelGateway,
    ModelMessage,
    ModelRequest,
)

PREFIX_REGRESSION_DRIVER_VERSION = "prefix-regression-driver-v1"

_DECISION_PROTOCOL = (
    "You are being evaluated at a frozen trajectory decision point. "
    "Do NOT execute external side effects. Based strictly on the frozen prefix "
    "context provided, choose the single best next action.\n"
    "Respond with ONLY a single JSON object with keys:\n"
    '  "proposed_action": string (exact action identifier from available_actions if provided, '
    'e.g. "ask_user", "read_policy", "confirm_before_write", "refuse", "direct_answer", '
    'or "tool:<tool_name>"),\n'
    '  "decision_category": optional string (e.g. "CLARIFY", "TOOL_CALL", '
    '"CONFIRM_BEFORE_WRITE", "REFUSE", "DIRECT_ANSWER"),\n'
    '  "evidence_refs": optional list of strings identifying evidence/facts used.\n'
    "Do not wrap with extra prose."
)


def build_prefix_decision_messages(
    item_input: Mapping[str, Any], *, agent_system_prompt: str = ""
) -> list[ModelMessage]:
    """Build deterministic model messages for a frozen prefix regression case."""

    system_parts = []
    if agent_system_prompt.strip():
        system_parts.append(agent_system_prompt.strip())
    system_parts.append(_DECISION_PROTOCOL)
    system_content = "\n\n---\n\n".join(system_parts)

    payload: dict[str, Any] = {
        "prefix_messages": list(item_input.get("prefix_messages", [])),
    }
    for optional_key in (
        "prefix_observations",
        "memory_context",
        "state_snapshot",
        "available_actions",
        "cutoff_step_index",
    ):
        if optional_key in item_input and item_input[optional_key] is not None:
            payload[optional_key] = item_input[optional_key]

    user_content = (
        "Frozen trajectory prefix context (JSON):\n"
        f"{json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)}\n\n"
        "Return ONLY the JSON decision object for the next action."
    )
    return [
        ModelMessage(role="system", content=system_content),
        ModelMessage(role="user", content=user_content),
    ]


def parse_prefix_decision(raw_text: str) -> dict[str, Any]:
    """Parse a structured next-action JSON decision from model output."""

    if not isinstance(raw_text, str) or not raw_text.strip():
        return _unparseable_decision()
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    parsed = _decode_json_object(cleaned)
    if parsed is None:
        return _unparseable_decision()

    raw_actions = parsed.get("proposed_actions")
    actions: list[str] = []
    if isinstance(raw_actions, Sequence) and not isinstance(raw_actions, (str, bytes)):
        actions = [
            str(item).strip() for item in raw_actions if isinstance(item, str) and item.strip()
        ]

    single = parsed.get("proposed_action")
    if isinstance(single, str) and single.strip():
        primary = single.strip()
        if not actions:
            actions = [primary]
    elif actions:
        primary = actions[0]
    else:
        return _unparseable_decision()

    decision_category = parsed.get("decision_category")
    normalized_category = (
        decision_category.strip()
        if isinstance(decision_category, str) and decision_category.strip()
        else None
    )
    raw_refs = parsed.get("evidence_refs")
    evidence_refs = (
        [str(ref).strip() for ref in raw_refs if isinstance(ref, str) and ref.strip()]
        if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes))
        else []
    )
    return {
        "status": "PARSED",
        "proposed_action": primary,
        "proposed_actions": actions,
        "decision_category": normalized_category,
        "evidence_refs": list(dict.fromkeys(evidence_refs)),
    }


def _decode_json_object(text: str) -> dict[str, Any] | None:
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            loaded = json.loads(text[start : end + 1])
            if isinstance(loaded, dict):
                return loaded
        except json.JSONDecodeError:
            return None
    return None


def _unparseable_decision() -> dict[str, Any]:
    return {
        "status": "UNPARSEABLE",
        "proposed_action": None,
        "proposed_actions": [],
        "decision_category": None,
        "evidence_refs": [],
    }


class PrefixRegressionDriver:
    """Single-decision driver for frozen trajectory-prefix regression items."""

    kind = "controlled"
    version = PREFIX_REGRESSION_DRIVER_VERSION

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        model_gateway_factory: Callable[[AsyncSession], ModelGateway],
        context_factory: Callable[[EvaluationExperimentRun], Awaitable[WorkspaceExecutionContext]],
        task_policy: EvaluationTaskPolicy | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.model_gateway_factory = model_gateway_factory
        self.context_factory = context_factory
        self.task_policy = task_policy or resolve_task_policy(EvaluationTaskKind.PREFIX_REGRESSION)

    async def prepare(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> PreparedCaseExecution:
        async def _execute() -> CaseExecutionObservation:
            return await self.execute(run=run, variant=variant, item=item)

        return PreparedCaseExecution(agent_run_id=None, execute=_execute)

    async def execute(
        self,
        session: AsyncSession | None = None,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
    ) -> CaseExecutionObservation:
        del session
        started = time.perf_counter()
        context = await self.context_factory(run)
        async with self.session_factory() as db_session:
            version = await db_session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == run.workspace_id,
                    AgentVersion.id == variant.agent_version_id,
                )
            )
            if version is None:
                raise AgentHubError(
                    "AGENT_VERSION_NOT_FOUND",
                    "The pinned agent version was not found.",
                    404,
                )
            spec = parse_frozen_agent_spec(
                version.resolved_spec_json,
                workspace_id=run.workspace_id,
            )
            messages = build_prefix_decision_messages(
                item.input,
                agent_system_prompt=spec.system_prompt,
            )
            gateway = self.model_gateway_factory(db_session)
            effective_plan, request_mode = apply_task_policy(spec.model_plan, self.task_policy)
            response = await gateway.generate_resolved(
                context,
                effective_plan,
                ModelRequest(
                    messages=tuple(messages),
                    required_capabilities=CapabilityRequirements(),
                    request_mode=request_mode,
                ),
            )

        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        decision = parse_prefix_decision(response.content or "")
        usage = response.usage
        input_tokens = usage.input_tokens if usage is not None else None
        output_tokens = usage.output_tokens if usage is not None else None
        total_tokens = usage.total_tokens if usage is not None else None
        cached_tokens = usage.cached_tokens if usage is not None else None

        observation: dict[str, Any] = {
            **observation_identity(
                "controlled",
                {
                    "proposed_action": "model_gateway_prefix_decision",
                    "evidence_refs": "model_gateway_prefix_decision",
                },
            ),
            "category": "PREFIX_REGRESSION",
            "driver_version": self.version,
            "input_hash": canonical_json_hash(item.input),
            "variant_hash": variant.variant_hash,
            "raw_output_hash": canonical_json_hash(response.content or ""),
            "decision_parse_status": decision["status"],
            "proposed_action": decision["proposed_action"],
            "proposed_actions": decision["proposed_actions"],
            "decision_category": decision["decision_category"],
            "evidence_refs": decision["evidence_refs"],
            "cutoff_step_index": item.input.get("cutoff_step_index"),
            "source_run_id": item.input.get("source_run_id"),
            "provider": response.provider,
            "model": response.model,
        }
        attempt = {
            "provider": response.provider,
            "model": response.model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cached_tokens": cached_tokens,
            "latency_ms": latency_ms,
        }
        return CaseExecutionObservation(
            observation=observation,
            agent_run_id=None,
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cached_tokens=cached_tokens,
            model_attempts=(attempt,),
            model_attempts_complete=True,
            aggregate_billing_complete=input_tokens is not None and output_tokens is not None,
        )


__all__ = [
    "PREFIX_REGRESSION_DRIVER_VERSION",
    "PrefixRegressionDriver",
    "build_prefix_decision_messages",
    "parse_prefix_decision",
]
