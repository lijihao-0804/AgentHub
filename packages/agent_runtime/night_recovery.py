"""Experimental read-only ticket verification. No Run or approval mutation."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from packages.approvals.contracts import ApprovalExecutionStatus
from packages.approvals.receipt_connector import (
    ReceiptConnector,
    ReceiptEvidence,
    query_action_receipt,
)
from packages.core.canonical.json_hash import canonical_json_hash


@dataclass(frozen=True)
class Verification:
    ticket_ref: str | None = None
    # Diagnostic only: original service checks conclusion, not receipt equality.
    same_success_status: bool = False


def _succeeded(evidence: ReceiptEvidence) -> bool:
    return evidence.verified_conclusion == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED


async def verify_ticket(
    reader: ReceiptConnector | None,
    *,
    workspace_id: UUID,
    logical_action_id: str,
    idempotency_key: str,
    permitted: Callable[[], bool],
    retry_absence: bool,
) -> Verification:
    """For an already unknown write, ask only its trusted workspace ledger.

    An empty result leaves UNKNOWN_OUTCOME / NEEDS_ATTENTION intact.
    The caller still owns authorization and locked persistence at reconciliation.
    """

    async def read():
        if permitted() is not True:
            return None
        result = await query_action_receipt(
            reader,
            workspace_id=workspace_id,
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
        )
        return result if permitted() is True else None

    if reader is None or not logical_action_id or not idempotency_key:
        return Verification()
    first = await read()
    if (
        retry_absence
        and first
        and first.source == "https-ledger"
        and first.external_status == "NOT_FOUND"
        and not first.found
        and first.receipt is None
        and not first.authoritative
    ):
        await asyncio.sleep(0.01)
        first = await read()
    if not first or not _succeeded(first):
        return Verification()
    digest = canonical_json_hash(first.receipt)
    second = await read()
    if not second or not _succeeded(second):
        return Verification()
    if (
        first.source != "https-ledger"
        or second.source != first.source
        or digest != canonical_json_hash(second.receipt)
    ):
        return Verification(same_success_status=True)
    ref = (second.receipt or {}).get("ticket_ref")
    if not isinstance(ref, str) or not re.fullmatch(r"T-[a-f0-9]{32}", ref):
        return Verification(same_success_status=True)
    return Verification(ref, same_success_status=True)
