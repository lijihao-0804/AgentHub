"""Large tool-output offloading and paginated artifact pointer readback.

Follows the context-offloading pattern used by long-horizon agent runtimes
(Manus / Claude Code): when a non-RAG tool returns a payload larger than
``DEFAULT_OFFLOAD_THRESHOLD_BYTES``, store the full text in a run-scoped
offload store and inject a compact preview + pointer stub into the prompt.
The model can inspect arbitrary slices via the read-only ``read_artifact``
tool without blowing up the context window or losing raw data.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)

READ_ARTIFACT = "read_artifact"
# Keep this value stable for callers and checkpoints that still import or
# reference the original builtin identity.
READ_TOOL_ARTIFACT = "read_tool_artifact"
LEGACY_READ_TOOL_ARTIFACT = READ_TOOL_ARTIFACT
DEFAULT_OFFLOAD_THRESHOLD_BYTES = 8_192
DEFAULT_PREVIEW_CHARS = 600
DEFAULT_READ_LIMIT_CHARS = 2_000
MAX_READ_LIMIT_CHARS = 8_000
MAX_READ_LIMIT_BYTES = 32_000
MAX_OFFLOADED_ARTIFACTS = 8
MAX_OFFLOADED_BYTES = 256_000

_READ_TOOL_ARTIFACT_REVISION_ID = UUID("00000000-0000-0000-0000-00000000a002")
_EXCLUDED_TOOLS = RAG_EVIDENCE_TOOL_IDENTITIES | frozenset(
    {READ_ARTIFACT, LEGACY_READ_TOOL_ARTIFACT}
)


@dataclass(frozen=True, slots=True)
class OffloadResult:
    offloaded: bool
    inline_content: str
    artifact_ref: str | None = None
    stored_entry: dict[str, Any] | None = None


def read_tool_artifact_definition(
    *, identity: str = READ_TOOL_ARTIFACT
) -> ToolDefinition:
    """Return the read-only builtin tool definition for reading offloaded tool outputs."""
    if identity not in {READ_ARTIFACT, READ_TOOL_ARTIFACT}:
        raise ValueError("identity must be read_artifact or read_tool_artifact")
    return ToolDefinition(
        identity=identity,
        revision_id=_READ_TOOL_ARTIFACT_REVISION_ID,
        spec_hash=(
            "builtin:read_artifact:v2"
            if identity == READ_ARTIFACT
            else "builtin:read_tool_artifact:v1"
        ),
        description=(
            "Read a bounded slice of a tool output by artifact_ref. "
            "Use next_offset with the same unit and filter to continue a previous page; "
            "do NOT use for knowledge base search (use search_knowledge) or conversation history "
            "(use thread_history_search). Example: {\"artifact_ref\": \"offload-call-1\", "
            "\"offset\": 0, \"limit\": 2000}."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["artifact_ref"],
            "properties": {
                "artifact_ref": {
                    "type": "string",
                    "description": "The artifact_ref returned in an offloaded tool output stub.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Zero-based offset after filtering, in the selected unit.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_READ_LIMIT_CHARS,
                    "description": "Maximum number of units to return.",
                },
                "unit": {
                    "type": "string",
                    "enum": ["chars", "bytes", "lines"],
                    "description": (
                        "Whether offset and limit count characters, UTF-8 bytes, or lines."
                    ),
                },
                "pattern": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Optional literal keyword. Only matching lines are returned.",
                },
            },
        },
        effect=ToolEffect.READ,
        risk_level=ToolRisk.LOW,
        approval_policy=ToolApprovalPolicy.NEVER,
        timeout_seconds=5,
        source_kind=ToolSourceKind.BUILTIN,
    )


def bound_offloaded_outputs(
    outputs: Mapping[str, Mapping[str, Any]],
    *,
    max_artifacts: int = MAX_OFFLOADED_ARTIFACTS,
    max_bytes: int = MAX_OFFLOADED_BYTES,
) -> dict[str, Mapping[str, Any]]:
    """Retain a small newest-first window of raw artifacts in checkpoint state.

    The newest artifact is retained even when it alone exceeds ``max_bytes``
    so a single large result remains readable. Older artifacts can expire from
    the run-local window and will then return ``ARTIFACT_NOT_FOUND``.
    """

    if (
        not isinstance(outputs, Mapping)
        or max_artifacts <= 0
        or max_bytes <= 0
    ):
        return {}
    retained: list[tuple[str, Mapping[str, Any]]] = []
    retained_bytes = 0
    for artifact_ref, entry in reversed(tuple(outputs.items())):
        if not isinstance(artifact_ref, str) or not isinstance(entry, Mapping):
            continue
        content = entry.get("content")
        if not isinstance(content, str):
            continue
        entry_bytes = len(content.encode("utf-8"))
        if retained and (
            len(retained) >= max_artifacts
            or retained_bytes + entry_bytes > max_bytes
        ):
            continue
        retained.append((artifact_ref, entry))
        retained_bytes += entry_bytes
    return {artifact_ref: entry for artifact_ref, entry in reversed(retained)}


def maybe_offload_tool_output(
    *,
    tool_name: str,
    tool_call_id: str,
    serialized_content: str,
    threshold_bytes: int = DEFAULT_OFFLOAD_THRESHOLD_BYTES,
    preview_chars: int = DEFAULT_PREVIEW_CHARS,
) -> OffloadResult:
    """Offload an oversized non-RAG tool output into a compact pointer stub."""
    if tool_name in _EXCLUDED_TOOLS or threshold_bytes <= 0:
        return OffloadResult(offloaded=False, inline_content=serialized_content)
    encoded_len = len(serialized_content.encode("utf-8"))
    if encoded_len <= threshold_bytes:
        return OffloadResult(offloaded=False, inline_content=serialized_content)

    artifact_ref = f"offload-{tool_call_id}"
    total_lines = serialized_content.count("\n") + 1
    preview = serialized_content[:preview_chars]
    stub = {
        "offloaded": True,
        "artifact_ref": artifact_ref,
        "tool": tool_name,
        "original_bytes": encoded_len,
        "total_chars": len(serialized_content),
        "total_lines": total_lines,
        "preview": preview,
        "hint": (
            f"Full output offloaded ({encoded_len} bytes). "
            f"Call {READ_ARTIFACT}(artifact_ref='{artifact_ref}', offset=0, limit=2000) "
            "to inspect specific slices."
        ),
    }
    stored_entry = {
        "artifact_ref": artifact_ref,
        "tool": tool_name,
        "content": serialized_content,
        "original_bytes": encoded_len,
        "total_chars": len(serialized_content),
        "total_lines": total_lines,
    }
    return OffloadResult(
        offloaded=True,
        inline_content=json.dumps(stub, ensure_ascii=False, separators=(",", ":")),
        artifact_ref=artifact_ref,
        stored_entry=stored_entry,
    )


def read_offloaded_slice(
    store: Mapping[str, Mapping[str, Any]],
    arguments: Mapping[str, Any],
    *,
    max_result_tokens: int | None = None,
) -> dict[str, Any]:
    """Read a bounded slice from an offloaded tool output store.

    Character offsets remain the default for backwards compatibility. Callers
    may opt into UTF-8 byte offsets or line windows, and ``pattern`` performs
    a literal, case-sensitive line filter before the requested window is
    applied. The store is run-scoped, so this helper never accepts a path or
    an external URL.
    """
    artifact_ref = arguments.get("artifact_ref")
    if not isinstance(artifact_ref, str) or not artifact_ref.strip():
        return {
            "error_code": "INVALID_ARGUMENT",
            "message": "artifact_ref must be a non-empty string.",
        }
    entry = store.get(artifact_ref.strip())
    if not isinstance(entry, Mapping) or not isinstance(entry.get("content"), str):
        return {
            "error_code": "ARTIFACT_NOT_FOUND",
            "message": "The requested artifact_ref was not found.",
        }

    offset = arguments.get("offset", 0)
    limit = arguments.get("limit", DEFAULT_READ_LIMIT_CHARS)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return {
            "error_code": "INVALID_ARGUMENT",
            "message": "offset must be a non-negative integer.",
        }
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_READ_LIMIT_CHARS
    ):
        return {
            "error_code": "INVALID_ARGUMENT",
            "message": f"limit must be an integer between 1 and {MAX_READ_LIMIT_CHARS}.",
        }

    unit = arguments.get("unit", "chars")
    if not isinstance(unit, str) or unit not in {"chars", "bytes", "lines"}:
        return {
            "error_code": "INVALID_ARGUMENT",
            "message": "unit must be one of chars, bytes, or lines.",
        }
    pattern = arguments.get("pattern")
    if pattern is not None and (
        not isinstance(pattern, str) or len(pattern) > 200
    ):
        return {
            "error_code": "INVALID_ARGUMENT",
            "message": "pattern must be a string of at most 200 characters.",
        }

    content = entry["content"]
    if pattern:
        content = "".join(line for line in content.splitlines(keepends=True) if pattern in line)
    start = offset
    source = content
    if unit == "lines":
        source = content.splitlines(keepends=True)
    elif unit == "bytes":
        source = content.encode()
        while start < len(source) and (source[start] & 0xC0) == 0x80:
            start += 1
    total_units = len(source)
    metadata = {
        "artifact_ref": artifact_ref.strip(),
        "tool": entry.get("tool"),
        "offset": offset,
        "limit": limit,
        "unit": unit,
        "pattern": pattern,
        "total_chars": len(entry["content"]),
        "total_units": total_units,
    }

    def page(count: int) -> dict[str, Any]:
        end = min(start + count, total_units)
        if unit == "bytes":
            # Round down to a boundary, except that a tiny page still
            # delivers one complete character so pagination always progresses.
            while start < end < total_units and (source[end] & 0xC0) == 0x80:
                end -= 1
            if end == start and start < total_units:
                end += 1
                while end < total_units and (source[end] & 0xC0) == 0x80:
                    end += 1
            sliced = source[start:end].decode()
        elif unit == "lines":
            sliced = "".join(source[start:end])
        else:
            sliced = source[start:end]
        return {
            **metadata,
            "has_more": end < total_units,
            "next_offset": end if end < total_units else None,
            "content": sliced,
        }

    def fits(candidate: dict[str, Any]) -> bool:
        if len(candidate["content"]) > MAX_READ_LIMIT_CHARS:
            return False
        if max_result_tokens is None:
            return True
        encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        # Conservative UTF-8 ceiling includes room for the observation envelope.
        return len(encoded.encode()) + 128 <= max_result_tokens

    low, high = 1, min(limit, max(1, total_units - start))
    best = None
    while low <= high:
        middle = (low + high) // 2
        candidate = page(middle)
        if fits(candidate):
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is None:
        return {
            "error_code": "ARTIFACT_PAGE_TOO_LARGE",
            "message": "Use unit=chars with a shorter filter or a larger tool budget.",
        }
    return best


# CE-01 names the capability generically. Keep the existing identity and
# function as the published compatibility surface while exposing the generic
# helper to adapters and tests.
read_artifact = read_offloaded_slice


__all__ = [
    "DEFAULT_OFFLOAD_THRESHOLD_BYTES",
    "DEFAULT_PREVIEW_CHARS",
    "DEFAULT_READ_LIMIT_CHARS",
    "MAX_READ_LIMIT_CHARS",
    "MAX_READ_LIMIT_BYTES",
    "MAX_OFFLOADED_ARTIFACTS",
    "MAX_OFFLOADED_BYTES",
    "LEGACY_READ_TOOL_ARTIFACT",
    "OffloadResult",
    "READ_ARTIFACT",
    "READ_TOOL_ARTIFACT",
    "maybe_offload_tool_output",
    "bound_offloaded_outputs",
    "read_offloaded_slice",
    "read_artifact",
    "read_tool_artifact_definition",
]
