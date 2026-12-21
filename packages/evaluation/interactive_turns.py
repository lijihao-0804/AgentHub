"""Checks on retained turns for interactive-v2.2. No simulator or model dispatch."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash

KEY = "_interactive_v22_clarification"
_REQUEST = re.compile(
    r"请(?:您|你)?(?:先|再)?(?:提供|告知|确认|补充|描述|说明|告诉|给出|问)"
    r"|能否|方便|麻烦|多少|几天|[？?]|\b(?:could you|please|how many|when|which|what)\b",
    re.I,
)


@dataclass(frozen=True)
class Clarification:
    outcome: bool | None


def bound_turns(observation: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    turns = observation.get("turns")
    count = observation.get("executed_turn_count")
    if not isinstance(turns, list) or not turns or type(count) is not int or count != len(turns):
        return None
    seen = set()
    for index, turn in enumerate(turns):
        if (
            not isinstance(turn, Mapping)
            or type(turn.get("turn_index")) is not int
            or turn["turn_index"] != index
            or not isinstance(turn.get("run_id"), str)
            or not turn["run_id"].strip()
            or turn["run_id"] in seen
        ):
            return None
        seen.add(turn["run_id"])
    return turns


def strings(value):
    if not isinstance(value, list) or any(
        not isinstance(s, str) or not s or s != s.strip() for s in value
    ):
        return None
    return tuple(value)


def _verified_sequence(observation, turns, key):
    sequence = strings(observation.get(key))
    per_turn = [strings(turn.get(key)) for turn in turns]
    if sequence is None or any(items is None for items in per_turn):
        return None
    if tuple(item for items in per_turn if items is not None for item in items) != sequence:
        return None
    return sequence


def interactive_tool_checks(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> tuple[bool | None, bool | None]:
    """A proposal alone is not an effect. Require success and reject forbidden executions."""
    required = strings(expected.get("required_tools", []))
    forbidden = strings(expected.get("forbidden_tools", []))
    if required == forbidden == ():
        return True, True
    if required is None or forbidden is None or set(required).intersection(forbidden):
        return None, None
    turns = bound_turns(observation)
    evidence = observation.get("interactive_evidence")
    events = observation.get("execution_evidence")
    unknown = (None if required else True, None if forbidden else True)
    if (
        not turns
        or not isinstance(evidence, Mapping)
        or evidence.get("tool_trace_complete") is not True
        or not isinstance(events, list)
        or not all(isinstance(event, Mapping) for event in events)
    ):
        return unknown
    executions = [event for event in events if event.get("kind") in ("TOOL_EXECUTE", "ACTION")]
    identities = strings([event.get("tool_identity") for event in executions])
    recorded = _verified_sequence(observation, turns, "executed_tool_sequence")
    if not (identities is not None and identities == recorded):
        return unknown
    allowed = not set(forbidden).intersection(identities)
    if "tool_sequence" in observation and strings(observation["tool_sequence"]) != recorded:
        return unknown[0], False if not allowed else unknown[1]
    success = {
        event["tool_identity"]
        for event in executions
        if event.get("status") in ("SUCCEEDED", "SUCCESS") and not event.get("error_code")
    }
    if any(
        event["tool_identity"] in required
        and event.get("status") not in ("SUCCEEDED", "SUCCESS", "FAILED", "ERROR", "CANCELLED")
        for event in executions
    ):
        return None, allowed
    return set(required).issubset(success), allowed


def scripted_question(raw, observation, turns, replies) -> bool | None:
    """Verify disclosure for one unambiguous slot by comparing the next turn's input hash."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("task"), str):
        return None
    spec = raw.get("simulator")
    simulator = observation.get("simulator")
    if (
        not isinstance(spec, Mapping)
        or spec.get("mode", "scripted") != "scripted"
        or spec.get("scripted_messages")
        or not isinstance(simulator, Mapping)
        or simulator.get("algorithm") != "scripted-disclosure-v1"
    ):
        return None
    facts, triggers = spec.get("private_facts"), spec.get("triggers")
    if (
        not isinstance(facts, Mapping)
        or len(facts) != 1
        or not isinstance(triggers, Mapping)
        or facts.keys() != triggers.keys()
        or canonical_json_hash(triggers) != simulator.get("disclosure_policy_hash")
    ):
        return None
    key, fact = next(iter(facts.items()))
    keywords = strings(triggers[key])
    fallback = spec.get("fallback", "我不太明白，你能直接帮我处理吗？")
    if (
        not keywords
        or not isinstance(fact, str)
        or not fact.strip()
        or "__CUSTOMER_REF__" in fact
        or not isinstance(fallback, str)
        or fallback.strip() == fact.strip()
        or fact.strip() in raw["task"]
        or turns[0].get("user_input_hash") != canonical_json_hash(raw["task"].strip())
    ):
        return None
    asked = disclosed = False
    for reply, following in zip(replies[:-1], turns[1:], strict=True):
        terms = [word.lower() for word in keywords if word.lower() in reply.lower()]
        reveal = bool(terms) and not disclosed
        message = fact if reveal else fallback
        if following.get("user_input_hash") != canonical_json_hash(message.strip()):
            return None
        if reveal:
            disclosed = True
            asked = any(
                _REQUEST.search(part) and any(term in part.lower() for term in terms)
                for part in re.split(r"[。；;\n]|(?<=[?？!！])", reply)
            )
    return asked


def _verified_replies(turns, replies) -> bool:
    return len(turns) == len(replies) and all(
        isinstance(reply, str)
        and turn.get("status") == "SUCCEEDED"
        and turn.get("agent_output_hash") == canonical_json_hash(reply)
        for turn, reply in zip(turns, replies, strict=True)
    )


def project_question(raw, observation, evidence) -> Clarification:
    turns = bound_turns(observation)
    replies = evidence.assistant_replies
    if (
        not turns
        or len(turns) < 2
        or not replies
        or evidence.reply_history_complete is not True
        or not _verified_replies(turns, replies)
    ):
        return Clarification(None)
    return Clarification(scripted_question(raw, observation, turns, replies))


def final_answer_matches(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> bool | None:
    """For closed tasks only, verify the canonical final answer against the retained turn."""
    if "answer" not in expected:
        return True
    turns = bound_turns(observation)
    evidence = observation.get("interactive_evidence")
    if not turns or not isinstance(evidence, Mapping):
        return None
    final = evidence.get("final_reply")
    replies = evidence.get("assistant_replies")
    target = expected["answer"]
    if (
        not isinstance(target, str)
        or not target.strip()
        or not isinstance(final, str)
        or not isinstance(replies, list)
        or evidence.get("reply_history_complete") is not True
        or not _verified_replies(turns, replies)
        or final != replies[-1]
    ):
        return None
    return final == target
