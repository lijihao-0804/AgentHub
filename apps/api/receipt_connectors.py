"""RT-02. Install once during API lifespan, before allocating database resources."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any
from uuid import UUID

import httpx
from fastapi import FastAPI

from packages.approvals.receipt_connector import (
    LedgerTemporarilyUnavailable,
    ReceiptConnector,
    ReceiptEvidence,
    WorkspaceReceiptConnector,
    ledger_evidence,
)
from packages.core.network_address import is_strict_global_address
from packages.mcp.security import authorize_endpoint, parse_endpoint_url


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate receipt field")
    return obj


class HttpsReceiptConnector:
    """GET only. The configured ledger must cover all writes in this workspace."""

    def __init__(self, base_url: str) -> None:
        if not re.fullmatch(
            r"https://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?(?:/[\w~-]+)*/?",
            base_url,
            re.ASCII,
        ):
            raise ValueError("Invalid receipt endpoint")
        endpoint = parse_endpoint_url(base_url)
        try:
            address = ip_address(endpoint.host)
        except ValueError:
            pass  # Resolve and authorize every answer at request time.
        else:
            if not is_strict_global_address(address):
                raise ValueError("Forbidden receipt endpoint")
        self._endpoint = endpoint

    async def _read(
        self,
        workspace_id: UUID,
        logical_action_id: str,
        idempotency_key: str,
        *,
        revalidate: bool = False,
    ):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", idempotency_key):
            raise ValueError("Invalid receipt key")
        async with asyncio.timeout(5):
            addresses = await authorize_endpoint(self._endpoint, allow_private_targets=False)
            url = httpx.URL(self._endpoint.url.rstrip("/") + "/receipts/" + idempotency_key)
            # Connect to the checked literal while verifying TLS against the original host.
            request = httpx.Request(
                "GET",
                url.copy_with(host=addresses[0]),
                headers={
                    "Host": url.netloc.decode("ascii"),
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    **({"Cache-Control": "no-cache, no-store"} if revalidate else {}),
                },
                extensions={"sni_hostname": self._endpoint.host},
            )
            return await _read_receipt(request)

    async def query_ticket(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        body = await self._read(workspace_id, logical_action_id, idempotency_key, revalidate=True)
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
        body = await self._read(workspace_id, logical_action_id, idempotency_key)
        return ledger_evidence(
            body,
            workspace_id=workspace_id,
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
        )


async def _read_receipt(request: httpx.Request) -> dict[str, Any] | None:
    # A single transport exchange avoids redirects, proxies and client URL logging.
    async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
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
                raise ValueError("Unexpected receipt response")
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > 65536:
                    raise ValueError("Receipt too large")
                data.extend(chunk)
            body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
            if not isinstance(body, dict):
                raise ValueError("Invalid receipt response")
            return body
        finally:
            await response.aclose()


def configure_receipt_connectors(
    app: FastAPI, *, mcp_readers: Mapping[UUID, ReceiptConnector] | None = None
) -> None:
    """Optional MCP readers must be explicitly authorized read-only adapters."""
    readers = dict(mcp_readers or {})
    paired = getattr(app.state.settings, "paired_ticket_workspaces", frozenset())
    if not paired <= getattr(app.state.settings, "adaptive_ticket_workspaces", frozenset()):
        raise ValueError("Paired ticket lookup requires adaptive ticket lookup")
    endpoints = getattr(app.state.settings, "receipt_endpoints", {})
    if (
        not getattr(app.state.settings, "adaptive_ticket_workspaces", frozenset())
        <= endpoints.keys()
    ):
        raise ValueError("Adaptive ticket lookup requires a workspace HTTPS ledger")
    for workspace_id, url in endpoints.items():
        if workspace_id in readers:
            raise ValueError("Multiple receipt readers for workspace")
        readers[workspace_id] = HttpsReceiptConnector(url)
    app.state.receipt_connector = WorkspaceReceiptConnector(readers) if readers else None
