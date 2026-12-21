"""Call-local MCP hooks. No remote identifiers, links or progress prose cross them."""

from __future__ import annotations

import base64
import math
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import anyio

from packages.core.redaction import redact_value

ProgressCallback = Callable[[float, float | None], Awaitable[None]]
ArtifactSink = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class McpHooks:
    workspace_id: UUID
    revision_id: UUID
    progress_callback: ProgressCallback
    artifact_sink: ArtifactSink | None


_hooks: ContextVar[McpHooks | None] = ContextVar("mcp_hooks", default=None)


@contextmanager
def bind_hooks(hooks: McpHooks) -> Iterator[None]:
    token = _hooks.set(hooks)
    try:
        yield
    finally:
        _hooks.reset(token)


def current_hooks(workspace_id: UUID, revision_id: UUID | None) -> McpHooks | None:
    hooks = _hooks.get()
    if hooks and (hooks.workspace_id, hooks.revision_id) == (workspace_id, revision_id):
        return hooks
    return None


_SENSITIVE_TAIL = re.compile(
    r"(?i)(?:authorization|bearer\b|basic\s+|password|passwd|secret|credential|cookie|"
    r"api[ _-]?key|token|signature|private[ _-]?key|-----BEGIN|sk-|gh[pousr]_|AKIA|"
    r"\S*(?:[/\\@]|://|www\.)|[a-z0-9_=-]{32,}).*"
)


def normalized_hint_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", value[:2048])
    text = "".join(c for c in text if not unicodedata.category(c).startswith("C") or c.isspace())
    return " ".join(text.split())


def business_hint(data: dict[str, Any] | None) -> str:
    """Use only a short prefix of the first text block. Never parse structured errors."""
    texts = (data or {}).get("content")
    if not isinstance(texts, list) or not texts or not isinstance(texts[0], str):
        return ""
    text = normalized_hint_text(texts[0])
    text = _SENSITIVE_TAIL.sub("[REDACTED]", text)
    text = redact_value(text).strip()
    if not text or text == "[REDACTED]":
        return ""
    return "Untrusted MCP tool hint: " + text[:220]


@dataclass
class ProgressRelay:
    callback: ProgressCallback
    last: float = -1
    remaining: int = 32

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        # The SDK awaits this on its notification path. Bound both volume and wait.
        if not self.remaining or not _number(progress) or progress <= self.last:
            return
        if total is not None and (not _number(total) or total <= 0 or progress > total):
            return
        self.last = progress
        self.remaining -= 1
        try:
            with anyio.move_on_after(0.025):
                await self.callback(progress, total)
        except Exception:  # noqa: BLE001 - telemetry cannot decide an action
            return


def _number(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 2**53 and math.isfinite(value)


_IMAGES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


@dataclass(frozen=True)
class Attachment:
    kind: str
    mime: str
    encoding: str
    body: str
    size: int


def decode_attachment(block: Any, remaining: int) -> Attachment:
    """Keep binary data as inert canonical base64 for CE-01's UTF-8 slice reader."""
    kind = getattr(block, "type", None)
    if kind in ("image", "audio"):
        mime = getattr(block, "mime_type", None)
        if kind == "audio":
            if mime not in ("audio/wav", "audio/x-wav"):
                raise ValueError
            mime = "audio/wav"
        elif mime not in _IMAGES:
            raise ValueError
        encoded = getattr(block, "data", None)
    elif kind == "resource":
        resource = getattr(block, "resource", None)
        text = getattr(resource, "text", None)
        encoded = getattr(resource, "blob", None)
        if isinstance(text, str) and encoded is None:
            size = len(text.encode())
            if size > remaining:
                raise OverflowError
            return Attachment(kind, "text/plain", "utf-8", text, size)
        if text is not None:
            raise ValueError
        mime = "application/octet-stream"
    else:
        raise ValueError
    if not isinstance(encoded, str) or not encoded:
        raise ValueError
    if len(encoded) > 4 * ((remaining + 2) // 3):
        raise OverflowError
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > remaining:
        raise OverflowError
    if base64.b64encode(raw).decode() != encoded:
        raise ValueError
    # Only check the WAV envelope. Never invoke a codec on remote content.
    if kind == "audio" and (
        len(raw) < 12
        or raw[:4] != b"RIFF"
        or raw[8:12] != b"WAVE"
        or int.from_bytes(raw[4:8], "little") != len(raw) - 8
    ):
        raise ValueError
    return Attachment(kind, mime, "base64", encoded, len(raw))
