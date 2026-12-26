"""Deciding what, if anything, one finished turn is worth remembering.

This runs after the user already has their answer, in a different process, and
it is allowed to fail. Nothing here may raise into a run: a turn that succeeded
and then failed to produce a memory is a turn that succeeded.

The prompt asks for durable statements only and the code does not trust the
answer. Everything that comes back goes through the write gate in
``packages.memory.store``; this module's job is to get a small JSON array out
of a model and turn it into candidates.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from packages.memory.admission import restricted_source, sensitive_memory_text
from packages.memory.contracts import (
    MAX_EVIDENCE_LENGTH,
    MAX_MEMORIES_PER_TURN,
    MAX_MEMORY_LENGTH,
    MAX_PROMPT_INPUT,
    MemoryCandidate,
    SelectedMemory,
)
from packages.memory.models import MEMORY_KINDS
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelResponse

logger = logging.getLogger(__name__)

MAX_EXISTING_CONTEXT_MEMORIES = 10

SHARED_MEMORY_INSTRUCTIONS = (
    "You extract only explicitly shared team memories from one user's message.\n"
    "\n"
    "A line is eligible ONLY when it is standalone and begins with the English "
    'marker "Team memory" (case-insensitive) or the Chinese marker "团队记忆", '
    'followed by either an ASCII colon (":") or a full-width colon ("："). '
    "Ignore every other line, including personal, sensitive, conflicting, "
    "quoted, or merely adjacent statements. The marker is the user's explicit "
    "authorization to share that one statement with the workspace.\n"
)

PRIVATE_MEMORY_INSTRUCTIONS = (
    "Extract durable work preferences, project constraints and decisions that "
    "this user explicitly stated for future conversations with this agent. "
    "Keep only facts useful beyond this turn. Exclude credentials, secrets, "
    "health information and other sensitive personal information.\n"
)

EXTRACTION_FORMAT = (
    "\n"
    "Do NOT remember: anything specific to this one question, any assistant "
    "answer or reasoning, greetings, temporary state, guesses, personal profile "
    "facts, or anything the user did not actually assert.\n"
    "\n"
    "Most exchanges contain nothing worth remembering. Returning an empty array "
    "is the correct and expected answer, and is much better than inventing "
    "something.\n"
    "\n"
    "Reply with JSON only, no prose and no code fence, in exactly this shape:\n"
    '{"memories": [{"content": "<one short standalone sentence>", '
    '"kind": "FACT|PREFERENCE|DECISION|CONSTRAINT", '
    '"evidence": "<exact non-empty quote from the user message>", '
    '"supersedes_id": "<optional id from existing_active_memories if this '
    'statement contradicts, updates, or replaces that memory, otherwise null>"}]}\n'
    "When existing_active_memories is provided and a new memory contradicts or "
    "updates one of them (even implicitly, e.g. relocating from Beijing to "
    "Shanghai or changing a tool/style preference), set supersedes_id to that "
    "exact id. Never invent an id that is not in existing_active_memories.\n"
    f"At most {MAX_MEMORIES_PER_TURN} entries. Each content under "
    f"{MAX_MEMORY_LENGTH} characters, written so it makes sense on its own "
    "without this conversation. The evidence must be an exact quote from the "
    "user message, no longer than "
    f"{MAX_EVIDENCE_LENGTH} characters. Write each memory in the language the "
    "user used."
)

SHARED_EXTRACTION_FORMAT = (
    "\n"
    "For every eligible marked line, remove its corresponding marker and "
    'colon, then copy the remaining statement exactly into "content". Copy '
    'the original complete marked line exactly into "evidence", preserving '
    "its original spelling, case, and colon. Do not summarize, paraphrase, "
    "split, combine, or answer it. Do not infer a team memory from an "
    "unmarked sentence.\n"
    "\n"
    "Most exchanges contain no eligible marked line. Returning an empty array "
    "is the correct and expected answer, and is much better than inventing "
    "something.\n"
    "\n"
    "Reply with JSON only, no prose and no code fence, in exactly this shape:\n"
    '{"memories": [{"content": "<statement after the marker, copied exactly>", '
    '"kind": "FACT|PREFERENCE|DECISION|CONSTRAINT", '
    '"evidence": "<complete marked line copied exactly>"}]}\n'
    f"At most {MAX_MEMORIES_PER_TURN} entries. Each content under "
    f"{MAX_MEMORY_LENGTH} characters. The evidence must be the original "
    f"complete marked line and no longer than {MAX_EVIDENCE_LENGTH} characters. "
    "Write each memory in the language the user used."
)


EXTRACTION_SYSTEM_PROMPT = SHARED_MEMORY_INSTRUCTIONS + SHARED_EXTRACTION_FORMAT


@dataclass(frozen=True, slots=True)
class TurnForExtraction:
    user_input: str
    # Kept as an optional source-compatible field for callers that still build
    # the old DTO. It is deliberately never sent to the extractor.
    final_output: str | None = None
    # Top-K active memories belonging strictly to this user+agent, included so
    # the extractor can flag implicit contradictions in the same model call.
    existing_memories: tuple[SelectedMemory, ...] = ()


def _excerpt(value: str, limit: int) -> str:
    value = (value or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def extraction_request(turn: TurnForExtraction, *, private: bool = False) -> ModelRequest:
    instructions = (
        PRIVATE_MEMORY_INSTRUCTIONS + EXTRACTION_FORMAT
        if private
        else SHARED_MEMORY_INSTRUCTIONS + SHARED_EXTRACTION_FORMAT
    )
    user_payload: dict[str, object] = {"user": _excerpt(turn.user_input, MAX_PROMPT_INPUT)}
    if private and turn.existing_memories:
        user_payload["existing_active_memories"] = [
            {
                "id": str(memory.id),
                "kind": memory.kind,
                "content": _excerpt(memory.content, MAX_MEMORY_LENGTH),
            }
            for memory in turn.existing_memories[:MAX_EXISTING_CONTEXT_MEMORIES]
        ]
    return ModelRequest(
        messages=(
            ModelMessage(role="system", content=instructions),
            ModelMessage(
                role="user",
                content=json.dumps(user_payload, ensure_ascii=False),
            ),
        )
    )


def _strip_fence(content: str) -> str:
    """Take the JSON object out of whatever the model wrapped it in.

    Asking for "JSON only" is a request, not a guarantee. Rather than fail the
    whole extraction on a stray code fence or a sentence of preamble, find the
    outermost braces and parse that.
    """

    text = (content or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return ""
    return text[start : end + 1]


def _parse_supersedes_id(
    raw: object, *, allowed_supersedes_ids: Collection[UUID] | None
) -> UUID | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        return None
    try:
        parsed = UUID(raw.strip())
    except ValueError:
        return None
    if allowed_supersedes_ids is not None and parsed not in allowed_supersedes_ids:
        return None
    return parsed


def parse_candidates(
    response: ModelResponse,
    *,
    user_input: str | None = None,
    allowed_supersedes_ids: Collection[UUID] | None = None,
) -> tuple[MemoryCandidate, ...]:
    if not isinstance(user_input, str) or restricted_source(user_input):
        return ()
    payload = _strip_fence(response.content)
    if not payload:
        return ()
    try:
        parsed = json.loads(payload)
    except ValueError:
        logger.info("memory_extraction_unparseable")
        return ()
    if not isinstance(parsed, dict):
        return ()
    entries = parsed.get("memories")
    if not isinstance(entries, list):
        return ()
    candidates: list[MemoryCandidate] = []
    for entry in entries[: MAX_MEMORIES_PER_TURN * 2]:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        kind = entry.get("kind", "FACT")
        evidence = entry.get("evidence")
        if not isinstance(content, str) or not isinstance(kind, str):
            continue
        if (
            not isinstance(evidence, str)
            or not evidence.strip()
            or len(evidence) > MAX_EVIDENCE_LENGTH
            or evidence not in user_input
            or restricted_source(content)
            or restricted_source(evidence)
            or sensitive_memory_text(content)
            or sensitive_memory_text(evidence)
        ):
            # One malformed candidate must not discard valid siblings.
            continue
        if kind.strip().upper() not in MEMORY_KINDS:
            kind = "FACT"
        supersedes_id = _parse_supersedes_id(
            entry.get("supersedes_id"),
            allowed_supersedes_ids=allowed_supersedes_ids,
        )
        candidates.append(
            MemoryCandidate(
                content=content,
                kind=kind.strip().upper(),
                evidence=evidence,
                supersedes_id=supersedes_id,
            )
        )
    return tuple(candidates)


__all__ = [
    "EXTRACTION_SYSTEM_PROMPT",
    "MAX_EXISTING_CONTEXT_MEMORIES",
    "TurnForExtraction",
    "extraction_request",
    "parse_candidates",
]
