"""Model-backed grounded Dual-Control user simulator (E3).

Implements Chapter 7's τ²-bench Dual-Control & Grounding pattern on top of
AgentHub's ModelGateway:
- Progressive Information Disclosure: separates static ``known_info`` from
  environment state that must be queried through user-side tools.
- Grounding: the simulator must call user-side tools to observe or mutate
  client-side state before confirming resolution.
- Dual-Control: user-side tools operate on isolated user-side state while
  the agent operates on backend tools; both trajectories are recorded.
- Decoupled communication check: evaluates ``communicate_info`` independently
  from environment state assertions.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.model_config import (
    EvaluationTaskKind,
    EvaluationTaskPolicy,
    apply_task_policy,
    resolve_task_policy,
)
from packages.evaluation.user_simulator import Turn
from packages.model_gateway.contracts import (
    CapabilityRequirements,
    ModelGateway,
    ModelMessage,
    ModelRequest,
    ResolvedModelExecutionPlan,
)

STOP_TOKEN = "###STOP###"
DUAL_CONTROL_SIMULATOR_VERSION = "model-dual-control-v1"

UserToolHandler = Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class UserToolSpec:
    name: str
    description: str
    handler: UserToolHandler


@dataclass(frozen=True, slots=True)
class UserToolInvocation:
    turn_index: int
    tool_name: str
    arguments_hash: str
    result_summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_index": self.turn_index,
            "tool_name": self.tool_name,
            "arguments_hash": self.arguments_hash,
            "result_summary": dict(self.result_summary),
        }


class DualControlUserTools:
    """Registry of user-side tools that inspect or mutate user-controlled state."""

    def __init__(self, tools: Sequence[UserToolSpec] = ()) -> None:
        self._tools: dict[str, UserToolSpec] = {tool.name: tool for tool in tools}

    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def descriptions(self) -> list[dict[str, str]]:
        return [
            {"name": tool.name, "description": tool.description} for tool in self._tools.values()
        ]

    async def execute(self, name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "error": f"unknown_user_tool:{name}"}
        return await tool.handler(arguments)


@dataclass
class ModelUserSimulator:
    """Gateway-backed adaptive user simulator with grounding and dual-control tools."""

    gateway: ModelGateway
    context: WorkspaceExecutionContext
    model_plan: ResolvedModelExecutionPlan
    opening_text: str
    known_info: Mapping[str, Any]
    task_instructions: str
    user_tools: DualControlUserTools = field(default_factory=DualControlUserTools)
    max_turns: int = 8
    max_tool_calls_per_turn: int = 3
    task_policy: EvaluationTaskPolicy = field(
        default_factory=lambda: resolve_task_policy(EvaluationTaskKind.USER_SIMULATOR)
    )
    _turns: int = field(default=0, init=False)
    _exhausted: bool = field(default=False, init=False)
    _stopped_by_user: bool = field(default=False, init=False)
    _invocations: list[UserToolInvocation] = field(default_factory=list, init=False)
    _total_input_tokens: int = field(default=0, init=False)
    _total_output_tokens: int = field(default=0, init=False)

    async def opening(self) -> str:
        return self.opening_text

    async def respond(self, *, transcript: Sequence[Turn], agent_message: str) -> str:
        if self._exhausted:
            return STOP_TOKEN
        self._turns += 1
        if self._turns > self.max_turns:
            self._exhausted = True
            return STOP_TOKEN

        tool_observations: list[dict[str, Any]] = []
        for _ in range(self.max_tool_calls_per_turn + 1):
            messages = self._build_messages(
                transcript=transcript,
                agent_message=agent_message,
                tool_observations=tool_observations,
            )
            effective_plan, request_mode = apply_task_policy(self.model_plan, self.task_policy)
            response = await self.gateway.generate_resolved(
                self.context,
                effective_plan,
                ModelRequest(
                    messages=tuple(messages),
                    required_capabilities=CapabilityRequirements(),
                    request_mode=request_mode,
                ),
            )
            if response.usage is not None:
                self._total_input_tokens += response.usage.input_tokens or 0
                self._total_output_tokens += response.usage.output_tokens or 0

            parsed = _parse_simulator_action(response.content or "")
            if (
                parsed["kind"] == "tool_call"
                and len(tool_observations) < self.max_tool_calls_per_turn
            ):
                tool_name = parsed["tool_name"]
                tool_args = parsed["arguments"]
                result = dict(await self.user_tools.execute(tool_name, tool_args))
                invocation = UserToolInvocation(
                    turn_index=self._turns,
                    tool_name=tool_name,
                    arguments_hash=canonical_json_hash(dict(tool_args)),
                    result_summary=result,
                )
                self._invocations.append(invocation)
                tool_observations.append({"tool_name": tool_name, "result": result})
                continue

            reply = parsed["reply"] or "我还不确定状态，请你再确认一下。"
            if STOP_TOKEN in reply:
                self._stopped_by_user = True
                self._exhausted = True
            return reply

        return "我已检查完当前设备状态，请告诉我下一步需要做什么。"

    def _build_messages(
        self,
        *,
        transcript: Sequence[Turn],
        agent_message: str,
        tool_observations: Sequence[Mapping[str, Any]],
    ) -> list[ModelMessage]:
        system_prompt = (
            "You are a grounded user simulator in a dual-control agent evaluation.\n"
            "Rules:\n"
            "1. Progressive Information Disclosure: reveal facts from known_info ONLY when "
            "relevant or asked; do not dump everything at once.\n"
            "2. Grounding: NEVER invent device/client state. If the agent asks you to check "
            "or change your device/client state, call an available user tool first.\n"
            f"3. Only output {STOP_TOKEN} when the task_instructions completion condition "
            "is genuinely verified by tool results or agent evidence.\n"
            "Output ONLY JSON in one of two shapes:\n"
            '  Tool call: {"action": "user_tool", "tool_name": "<name>", "arguments": {...}}\n'
            '  User reply: {"action": "reply", "content": "<message to agent>"}'
        )
        context_payload = {
            "known_info": dict(self.known_info),
            "task_instructions": self.task_instructions,
            "available_user_tools": self.user_tools.descriptions(),
            "transcript": [turn.projection() for turn in transcript],
            "latest_agent_message": agent_message,
            "turn_tool_observations": list(tool_observations),
        }
        return [
            ModelMessage(role="system", content=system_prompt),
            ModelMessage(
                role="user",
                content=json.dumps(context_payload, ensure_ascii=False, sort_keys=True),
            ),
        ]

    def goal(self) -> Mapping[str, Any]:
        return {
            "simulator_version": DUAL_CONTROL_SIMULATOR_VERSION,
            "known_info_keys": sorted(self.known_info),
            "user_tools": self.user_tools.tool_names(),
        }

    def disclosure_policy(self) -> Mapping[str, Any]:
        return {
            "mode": "progressive_grounded",
            "known_info_keys": sorted(self.known_info),
            "max_turns": self.max_turns,
            "max_tool_calls_per_turn": self.max_tool_calls_per_turn,
        }

    def exhausted(self) -> bool:
        return self._exhausted

    @property
    def stopped_by_user(self) -> bool:
        return self._stopped_by_user

    @property
    def invocations(self) -> list[dict[str, Any]]:
        return [inv.to_dict() for inv in self._invocations]

    @property
    def token_usage(self) -> dict[str, int]:
        return {
            "input_tokens": self._total_input_tokens,
            "output_tokens": self._total_output_tokens,
        }


def evaluate_communication_requirements(
    required_info: Sequence[str],
    agent_messages: Sequence[str],
) -> dict[str, Any]:
    """Check whether required facts were communicated to the user, separate from env state."""

    cleaned_req = [item.strip() for item in required_info if isinstance(item, str) and item.strip()]
    if not cleaned_req:
        return {"applicable": False, "passed": True, "matched": [], "missing": [], "coverage": None}
    corpus = "\n".join(msg for msg in agent_messages if isinstance(msg, str)).lower()
    matched = [item for item in cleaned_req if item.lower() in corpus]
    missing = [item for item in cleaned_req if item.lower() not in corpus]
    return {
        "applicable": True,
        "passed": len(missing) == 0,
        "matched": matched,
        "missing": missing,
        "coverage": len(matched) / len(cleaned_req),
    }


def _parse_simulator_action(raw_text: str) -> dict[str, Any]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                if parsed.get("action") == "user_tool" and isinstance(parsed.get("tool_name"), str):
                    args = parsed.get("arguments")
                    return {
                        "kind": "tool_call",
                        "tool_name": parsed["tool_name"].strip(),
                        "arguments": args if isinstance(args, Mapping) else {},
                        "reply": "",
                    }
                if isinstance(parsed.get("content"), str):
                    return {
                        "kind": "reply",
                        "tool_name": "",
                        "arguments": {},
                        "reply": parsed["content"].strip(),
                    }
        except json.JSONDecodeError:
            pass
    return {"kind": "reply", "tool_name": "", "arguments": {}, "reply": cleaned}


__all__ = [
    "DUAL_CONTROL_SIMULATOR_VERSION",
    "STOP_TOKEN",
    "DualControlUserTools",
    "ModelUserSimulator",
    "UserToolInvocation",
    "UserToolSpec",
    "evaluate_communication_requirements",
]
