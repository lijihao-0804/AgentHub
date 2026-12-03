"""Read-only external receipt query connector for manual reconciliation.

When an external write ends as UNKNOWN_OUTCOME, a human needs the *external* truth
(was the refund actually issued?) to reconcile. This module is the read-only port
for that lookup, keyed by ``logical_action_id`` and ``idempotency_key``. It never
mutates external state and never re-dispatches the write.

Two implementations ship here:

* :class:`LocalMcpReceiptConnector` — a deterministic in-process stand-in for a
  local demo MCP read tool (e.g. ``commerce-mcp.get_refund_status``). Tests and the
  local demo register receipts keyed by idempotency key.
* :class:`HttpReceiptConnector` — a real read-only GET connector against a demo MCP
  HTTP surface (``{base_url}/receipts/{idempotency_key}``), for wiring the actual
  local MCP server without depending on the governed MCP client in this slice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import httpx


@dataclass(frozen=True)
class ReceiptEvidence:
    logical_action_id: str
    idempotency_key: str
    found: bool
    external_status: str
    receipt: dict[str, Any] | None
    source: str
    retrieved_at: str


class ReceiptConnector(Protocol):
    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence: ...


def _now() -> str:
    return datetime.now(UTC).isoformat()


class LocalMcpReceiptConnector:
    """In-process stand-in for a local demo MCP read tool (deterministic, read-only)."""

    source = "local-mcp-demo"

    def __init__(self) -> None:
        self._by_idempotency: dict[str, dict[str, Any]] = {}

    def register(
        self,
        idempotency_key: str,
        *,
        external_status: str,
        receipt: dict[str, Any] | None = None,
    ) -> None:
        self._by_idempotency[idempotency_key] = {
            "external_status": external_status,
            "receipt": receipt,
        }

    def reset(self) -> None:
        self._by_idempotency.clear()

    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        del workspace_id  # demo store is process-local and test-scoped
        record = self._by_idempotency.get(idempotency_key)
        if record is None:
            return ReceiptEvidence(
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
                found=False,
                external_status="NOT_FOUND",
                receipt=None,
                source=self.source,
                retrieved_at=_now(),
            )
        return ReceiptEvidence(
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
            found=True,
            external_status=str(record["external_status"]),
            receipt=record.get("receipt"),
            source=self.source,
            retrieved_at=_now(),
        )


class HttpReceiptConnector:
    """Read-only GET against a demo MCP HTTP receipt surface.

    Expected response JSON: ``{"found": bool, "status": str, "receipt": {...}}``.
    Any transport/parse failure degrades to ``found=False`` with ``UNKNOWN`` so the
    human still sees "could not query" rather than a false confirmation.
    """

    source = "mcp-http"

    def __init__(self, base_url: str, *, timeout: float = 10.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        del workspace_id
        try:
            async with httpx.AsyncClient(timeout=self._timeout, trust_env=False) as client:
                resp = await client.get(f"{self._base_url}/receipts/{idempotency_key}")
            if resp.status_code == 404:
                return ReceiptEvidence(
                    logical_action_id=logical_action_id,
                    idempotency_key=idempotency_key,
                    found=False,
                    external_status="NOT_FOUND",
                    receipt=None,
                    source=self.source,
                    retrieved_at=_now(),
                )
            resp.raise_for_status()
            body = resp.json()
            return ReceiptEvidence(
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
                found=bool(body.get("found", True)),
                external_status=str(body.get("status", "UNKNOWN")),
                receipt=body.get("receipt"),
                source=self.source,
                retrieved_at=_now(),
            )
        except Exception:
            return ReceiptEvidence(
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
                found=False,
                external_status="UNKNOWN",
                receipt=None,
                source=self.source,
                retrieved_at=_now(),
            )


# Process-wide demo connector; the API can override via app.state.receipt_connector.
demo_receipt_connector = LocalMcpReceiptConnector()

__all__ = [
    "ReceiptEvidence",
    "ReceiptConnector",
    "LocalMcpReceiptConnector",
    "HttpReceiptConnector",
    "demo_receipt_connector",
]
