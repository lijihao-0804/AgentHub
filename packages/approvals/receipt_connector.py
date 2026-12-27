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

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import httpx2

from packages.approvals.contracts import ApprovalExecutionStatus
from packages.core.canonical.json_hash import canonical_json_hash
from packages.mcp.security import parse_endpoint_url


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


class LedgerTemporarilyUnavailable(ValueError):
    """Only a pinned GET returning 503 without Retry-After may signal this."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class WorkspaceReceiptConnector:
    """Select exactly one explicitly registered reader. Never try a second ledger."""

    def __init__(self, readers: Mapping[UUID, ReceiptConnector]) -> None:
        self._readers = dict(readers)

    def ticket_reader(self, workspace_id: UUID) -> ReceiptConnector | None:
        """Pin one registered adapter for the entire verification window."""
        return self._readers.get(workspace_id)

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
    body: dict[str, Any] | None,
    *,
    workspace_id: UUID,
    logical_action_id: str,
    idempotency_key: str,
    strict_ticket: bool = False,
) -> ReceiptEvidence:
    """A 404 (None) means absence of evidence, never proof of non-execution."""
    if body is None:
        return ReceiptEvidence(
            logical_action_id, idempotency_key, False, "NOT_FOUND", None, "https-ledger", _now()
        )
    if strict_ticket and set(body) != {
        "workspace_id",
        "logical_action_id",
        "idempotency_key",
        "found",
        "status",
        "receipt",
    }:
        raise ValueError("Ambiguous ticket envelope")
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
    ticket_probe: bool = False,
) -> ReceiptEvidence:
    if connector is not None:
        try:
            query = connector.query
            if ticket_probe:
                query = getattr(connector, "query_ticket", query)
            evidence = await query(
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
        except LedgerTemporarilyUnavailable:
            if ticket_probe:
                raise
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


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate receipt field")
    return result


class HttpReceiptConnector:
    """One pinned HTTPS GET. Only an explicitly bound ledger entry can confirm a write."""

    source = "mcp-http"

    def __init__(self, base_url: str, *, timeout: float = 10.0) -> None:
        self._base_url = base_url
        self._timeout = timeout

    async def _read(
        self, workspace_id: UUID, logical_id: str, key: str, *, revalidate: bool = False
    ):
        from packages.mcp.client import _Observation, _PinnedAsyncHTTPTransport

        if not re.fullmatch(
            r"https://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?(?:/[\w~-]+)*/?",
            self._base_url,
            re.ASCII,
        ) or not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", v) for v in (key, logical_id)):
            raise ValueError("Invalid receipt lookup")
        endpoint = parse_endpoint_url(self._base_url.rstrip("/") + "/receipts/" + key)
        request = httpx2.Request(
            "GET",
            endpoint.url,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "X-AgentHub-Workspace-Id": str(workspace_id),
                "X-AgentHub-Logical-Action-Id": logical_id,
                **({"Cache-Control": "no-cache, no-store"} if revalidate else {}),
            },
        )
        async with _PinnedAsyncHTTPTransport(
            endpoint, observation=_Observation(), allow_private_targets=False
        ) as transport:
            response = await transport.handle_async_request(request)
            try:
                if response.status_code == 404:
                    return None
                if response.status_code == 503 and "retry-after" not in response.headers:
                    raise LedgerTemporarilyUnavailable
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or response.headers.get("content-type", "").split(";")[0].strip().lower()
                    != "application/json"
                ):
                    raise ValueError("Invalid receipt response")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > 65536:
                        raise ValueError("Receipt too large")
                    data.extend(chunk)
                body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
                if not isinstance(body, dict):
                    raise ValueError("Invalid receipt response")
                canonical_json_hash(body)
                return body
            finally:
                await response.aclose()

    async def query_ticket(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        async with asyncio.timeout(self._timeout):
            body = await self._read(
                workspace_id, logical_action_id, idempotency_key, revalidate=True
            )
        return ledger_evidence(
            body,
            workspace_id=workspace_id,
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
            strict_ticket=True,
        )

    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        try:
            async with asyncio.timeout(self._timeout):
                body = await self._read(workspace_id, logical_action_id, idempotency_key)
            return ledger_evidence(
                body,
                workspace_id=workspace_id,
                logical_action_id=logical_action_id,
                idempotency_key=idempotency_key,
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
