"""Read-only external receipt query connector for manual reconciliation.

When an external write ends as UNKNOWN_OUTCOME, a human needs the *external* truth
(was the refund actually issued?) to reconcile. This module is the read-only port
for that lookup, keyed by ``logical_action_id`` and ``idempotency_key``. It never
mutates external state and never re-dispatches the write.

Two implementations ship here:

* :class:`LocalMcpReceiptConnector` — a deterministic in-process stand-in for a
  local demo MCP read tool (e.g. ``commerce-mcp.get_refund_status``). Tests and the
  local demo register receipts keyed by idempotency key.
* :class:`HttpReceiptConnector` — a read-only GET connector for an explicitly
  configured action receipt service (``{base_url}/receipts/{idempotency_key}``).
  The commerce MCP order-history tool does not implement this contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote
from uuid import UUID

import httpx

from packages.approvals.contracts import ApprovalExecutionStatus
from packages.core.canonical.json_hash import canonical_json_hash


@dataclass(frozen=True)
class ReceiptEvidence:
    logical_action_id: str
    idempotency_key: str
    found: bool
    external_status: str
    receipt: dict[str, Any] | None
    source: str
    retrieved_at: str
    authoritative: bool = False

    @property
    def verified_conclusion(self) -> ApprovalExecutionStatus | None:
        if not self.authoritative or not self.found or not self.receipt or not self.source:
            return None
        return {
            "SUCCEEDED": ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            "NOT_EXECUTED": ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
        }.get(self.external_status)


class ReceiptConnector(Protocol):
    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence: ...


def _now() -> str:
    return datetime.now(UTC).isoformat()


class WorkspaceReceiptConnector:
    """Select exactly one explicitly registered reader. Never try a second ledger."""

    def __init__(self, readers: Mapping[UUID, ReceiptConnector]) -> None:
        self._readers = dict(readers)

    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        return await query_action_receipt(
            self._readers.get(workspace_id),
            workspace_id=workspace_id,
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
        )


def ledger_evidence(
    body: dict[str, Any] | None, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
) -> ReceiptEvidence:
    """A 404 (None) means absence of evidence, never proof of non-execution."""
    if body is None:
        return ReceiptEvidence(
            logical_action_id, idempotency_key, False, "NOT_FOUND", None, "https-ledger", _now()
        )
    if (
        body.get("workspace_id") != str(workspace_id)
        or body.get("logical_action_id") != logical_action_id
        or body.get("idempotency_key") != idempotency_key
    ):
        raise ValueError("Receipt identity mismatch")
    if (
        body.get("found") is False
        and body.get("status") == "NOT_FOUND"
        and body.get("receipt") is None
    ):
        return ReceiptEvidence(
            logical_action_id, idempotency_key, False, "NOT_FOUND", None, "https-ledger", _now()
        )
    receipt = body.get("receipt")
    if (
        body.get("found") is not True
        or body.get("status") not in ("SUCCEEDED", "NOT_EXECUTED")
        or not isinstance(receipt, dict)
        or not receipt
    ):
        raise ValueError("Invalid receipt")
    return ReceiptEvidence(
        logical_action_id,
        idempotency_key,
        True,
        body["status"],
        receipt,
        "https-ledger",
        _now(),
        authoritative=True,
    )


async def query_action_receipt(
    connector: ReceiptConnector | None,
    *,
    workspace_id: UUID,
    logical_action_id: str,
    idempotency_key: str,
) -> ReceiptEvidence:
    if connector is not None:
        try:
            evidence = await connector.query(
                workspace_id=workspace_id,
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
            )
            if (
                isinstance(evidence, ReceiptEvidence)
                and type(evidence.authoritative) is bool
                and type(evidence.found) is bool
                and isinstance(evidence.external_status, str)
                and isinstance(evidence.source, str)
                and evidence.logical_action_id == logical_action_id
                and evidence.idempotency_key == idempotency_key
                and datetime.fromisoformat(evidence.retrieved_at).utcoffset() is not None
                and (evidence.receipt is None or isinstance(evidence.receipt, dict))
            ):
                if evidence.receipt is not None:
                    canonical_json_hash(evidence.receipt)
                return evidence
        except Exception:
            # A failed or invalid lookup leaves the action pending reconciliation.
            pass
    return ReceiptEvidence(
        logical_action_id, idempotency_key, False, "UNKNOWN", None, "unavailable", _now()
    )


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
    """Read-only GET against an action-keyed external receipt service.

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
                resp = await client.get(
                    f"{self._base_url}/receipts/{quote(idempotency_key, safe='')}"
                )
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
            if (
                type(body.get("found")) is not bool
                or not isinstance(body.get("status"), str)
                or (body.get("receipt") is not None and not isinstance(body["receipt"], dict))
                or body.get("logical_action_id", logical_action_id) != logical_action_id
                or body.get("idempotency_key", idempotency_key) != idempotency_key
            ):
                raise ValueError("Invalid receipt response")
            return ReceiptEvidence(
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
                found=body["found"],
                external_status=body["status"],
                receipt=body.get("receipt"),
                source=self.source,
                retrieved_at=_now(),
                authoritative=True,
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
    "WorkspaceReceiptConnector",
    "ledger_evidence",
    "LocalMcpReceiptConnector",
    "HttpReceiptConnector",
    "demo_receipt_connector",
    "query_action_receipt",
]
