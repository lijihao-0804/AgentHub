"""Run-local tool output manifests. Model-supplied strings never become storage keys."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from packages.agent_runtime.context_budget import ApproxTokenEstimator
from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.graph.tool_offload import (
    DEFAULT_OFFLOAD_THRESHOLD_BYTES,
    READ_ARTIFACT,
    READ_TOOL_ARTIFACT,
    read_offloaded_slice,
)
from packages.knowledge.blob_store import BlobStore, BlobStoreError
from packages.tools.contracts import ToolResult, ToolResultStatus

# MCP's logical result ceiling is 8 MiB. Leave room for JSON line separators.
_MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
READERS = frozenset({READ_ARTIFACT, READ_TOOL_ARTIFACT})
_EXCLUDED = RAG_EVIDENCE_TOOL_IDENTITIES | READERS
_DIGEST = re.compile("[0-9a-f]{64}")


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


@dataclass(frozen=True)
class RunToolArtifacts:
    store: BlobStore
    workspace_id: UUID
    run_id: UUID

    def _key(self, digest: str) -> str:
        if not _DIGEST.fullmatch(digest):
            raise BlobStoreError("BLOB_KEY_INVALID")
        return f"tool-results/v1/{self.workspace_id.hex}/{self.run_id.hex}/{digest}"

    def _reference(self, name: str, is_text: bool, digest: str) -> str:
        identity = _json([self.workspace_id.hex, self.run_id.hex, name, is_text, digest])
        return "art-" + hashlib.sha256(identity.encode()).hexdigest()[:32]

    async def stage(
        self,
        *,
        name: str,
        result: ToolResult,
        config: Mapping[str, Any],
        budget: int,
        manifests: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Persist before any lossy observation projection or read-node checkpoint."""
        if name in _EXCLUDED or result.status is not ToolResultStatus.SUCCESS:
            return None
        envelope = {"status": "SUCCESS", "trust": "UNTRUSTED"}
        if result.approval_decision is not None:
            envelope.update(
                approval_decision=result.approval_decision,
                approval_execution=result.approval_execution,
            )
        try:
            inline = _json({**envelope, "data": result.data})
            encoded = inline.encode()
        except (TypeError, ValueError, RecursionError):
            return None  # The existing non-serializable-result error remains authoritative.
        threshold = config.get("threshold_bytes", DEFAULT_OFFLOAD_THRESHOLD_BYTES)
        # Keep even moderately sized observations recoverable when they are later
        # micro-compacted, or the shared tool-result pool shrinks on another round.
        if len(encoded) <= threshold and len(inline) < 256 and len(encoded) + 128 <= budget:
            return None
        is_text = isinstance(result.data, str)
        body = (
            result.data
            if is_text
            else json.dumps(
                result.data, allow_nan=False, ensure_ascii=False, sort_keys=True, indent=0
            )
        )
        raw = body.encode()
        if len(raw) > _MAX_ARTIFACT_BYTES:
            raise BlobStoreError("TOOL_ARTIFACT_TOO_LARGE")
        digest = hashlib.sha256(raw).hexdigest()
        # The namespace is derived from authoritative run identity. Bind the
        # opaque reference to the tool and representation, even for equal bytes.
        ref = self._reference(name, is_text, digest)

        async def chunks():
            yield raw

        # A restored manifest can outlive its blob. Republish only from the
        # supplied result, never by dispatching the tool again on a read miss.
        key = self._key(digest)
        written = await self.store.put(key, chunks())
        if written.blob_key != key or written.size_bytes != len(raw):
            raise BlobStoreError("TOOL_ARTIFACT_INCOMPLETE")
        manifests[ref] = {
            "digest": digest,
            "size": len(raw),
            "tool": name,
            "format": "text" if is_text else "json",
        }

        envelope["artifact_ref"] = ref
        full = {**envelope, "data": result.data}
        estimator = ApproxTokenEstimator()
        if len(encoded) <= threshold and estimator.estimate(_json(full)) + 64 <= budget:
            return full
        stub = {
            **envelope,
            "offloaded": True,
            "original_bytes": len(raw),
            "format": manifests[ref]["format"],
            "hint": "Use read_artifact to read slices.",
        }
        for preview in (600, 160, 0):
            candidate = {**stub, "preview": body[:preview]} if preview else stub
            if estimator.estimate(_json(candidate)) + 64 <= budget:
                return candidate
        return {**envelope, "offloaded": True}

    async def load(self, entry: Mapping[str, Any]) -> str:
        digest, size = entry.get("digest"), entry.get("size")
        if (
            not isinstance(digest, str)
            or type(size) is not int
            or not 0 <= size <= _MAX_ARTIFACT_BYTES
        ):
            raise BlobStoreError("TOOL_ARTIFACT_INVALID")
        raw = bytearray()
        async for chunk in self.store.read(self._key(digest)):
            if len(raw) + len(chunk) > size:
                raise BlobStoreError("TOOL_ARTIFACT_INVALID")
            raw.extend(chunk)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise BlobStoreError("TOOL_ARTIFACT_INVALID")
        return raw.decode()

    async def read(
        self, manifests: Mapping[str, Any], arguments: Mapping[str, Any], *, budget: int
    ) -> dict[str, Any]:
        ref = arguments.get("artifact_ref")
        entry = manifests.get(ref.strip()) if isinstance(ref, str) else None
        if not isinstance(entry, Mapping):
            return read_offloaded_slice({}, arguments)
        # Old checkpoints hold inline strings. New ones carry only a digest and size.
        if "digest" in entry:
            try:
                # Equal bytes may already be present in a different Run. Verify
                # the manifest binding before opening even a matching local blob.
                name, fmt, digest = entry.get("tool"), entry.get("format"), entry["digest"]
                if (
                    not isinstance(name, str)
                    or fmt not in ("text", "json")
                    or not isinstance(digest, str)
                    or not _DIGEST.fullmatch(digest)
                    or re.sub(r"^history-[1-9][0-9]{0,9}-", "", ref.strip())
                    != self._reference(name, fmt == "text", digest)
                ):
                    raise BlobStoreError("TOOL_ARTIFACT_INVALID")
                entry = {**entry, "content": await self.load(entry)}
            except (OSError, ValueError):
                return {
                    "error_code": "ARTIFACT_UNAVAILABLE",
                    "message": "The stored artifact is missing or failed verification.",
                }
        return read_offloaded_slice({ref.strip(): entry}, arguments, max_result_tokens=budget)


__all__ = [
    "READERS",
    "RunToolArtifacts",
]
