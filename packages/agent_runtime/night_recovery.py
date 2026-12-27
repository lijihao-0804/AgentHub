"""Experimental read-only ticket verification. No Run or approval mutation."""

from __future__ import annotations

import asyncio
import inspect
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from uuid import UUID

from packages.approvals.contracts import ApprovalExecutionStatus
from packages.approvals.receipt_connector import (
    LedgerTemporarilyUnavailable,
    ReceiptConnector,
    ReceiptEvidence,
    WorkspaceReceiptConnector,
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


@dataclass(frozen=True)
class TicketProbe:
    """No evidence escapes on conflict, timeout or failed authorization."""

    attempts: int
    reason: str
    evidence: ReceiptEvidence | None = None

    @property
    def ticket_ref(self) -> str | None:
        if self.evidence and self.evidence.receipt:
            return self.evidence.receipt["ticket_ref"]
        return None


async def verify_ticket_adaptive(
    reader: ReceiptConnector | None,
    *,
    workspace_id: UUID,
    logical_action_id: str,
    idempotency_key: str,
    permitted: Callable[[], bool | Awaitable[bool]],
    max_reads: int = 4,
    timeout_ms: int = 2000,
    schedule: str = "immediate",
) -> TicketProbe:
    """Opt-in GET-only evidence for a ledger guaranteeing unique ticket lookup.

    Two consecutive matching successes are mandatory. Retry only before the
    first success, never an arbitrary UNKNOWN. The budget includes authorization,
    backoff and confirmation. Cancellation and application errors propagate.
    """
    if type(schedule) is not str or schedule not in ("immediate", "paired"):
        raise ValueError("Unknown read schedule")
    if type(max_reads) is not int or not 2 <= max_reads <= 6:
        raise ValueError("Expected 2..6 reads")
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 5000:
        raise ValueError("Expected a 1..5000 ms deadline")
    if not isinstance(workspace_id, UUID) or not all(
        type(key) is str and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", key)
        for key in (logical_action_id, idempotency_key)
    ):
        return TicketProbe(0, "identity")
    if isinstance(reader, WorkspaceReceiptConnector):
        reader = reader.ticket_reader(workspace_id)
    if reader is None:
        return TicketProbe(0, "no_reader")

    async def allowed() -> bool:
        value = permitted()
        return (await value if inspect.isawaitable(value) else value) is True

    loop = asyncio.get_running_loop()
    origin = loop.time()
    window = timeout_ms / 1000
    deadline = origin + window
    attempts = 0
    first_ref = None
    transient_seen = False
    try:
        async with asyncio.timeout_at(deadline):
            while attempts < max_reads:
                started = loop.time()
                if started >= deadline:
                    return TicketProbe(attempts, "deadline")
                if not await allowed():
                    return TicketProbe(attempts, "denied")
                if loop.time() >= deadline:
                    return TicketProbe(attempts, "deadline")
                attempts += 1
                try:
                    item = await query_action_receipt(
                        reader,
                        workspace_id=workspace_id,
                        logical_action_id=logical_action_id,
                        idempotency_key=idempotency_key,
                        ticket_probe=True,
                    )
                except LedgerTemporarilyUnavailable:
                    item = None
                if loop.time() >= deadline:
                    return TicketProbe(attempts, "deadline")
                # ReceiptEvidence is frozen, but an adapter can reuse its nested dict
                # while the asynchronous grant check yields to another request.
                if item is not None and item.receipt is not None:
                    item = replace(item, receipt=dict(item.receipt))
                if not await allowed():
                    return TicketProbe(attempts, "denied")
                if loop.time() >= deadline:
                    return TicketProbe(attempts, "deadline")
                if item is not None and item.source != "https-ledger":
                    return TicketProbe(attempts, "unverified")
                if item is not None and _succeeded(item):
                    receipt = item.receipt or {}
                    ref = receipt.get("ticket_ref")
                    if (
                        set(receipt) != {"ticket_ref"}
                        or type(ref) is not str
                        or not re.fullmatch(r"T-[a-f0-9]{32}", ref)
                    ):
                        return TicketProbe(attempts, "invalid_ticket")
                    if first_ref is None:
                        first_ref = ref
                        continue
                    if first_ref != ref:
                        return TicketProbe(attempts, "conflict")
                    return TicketProbe(attempts, "verified", item)
                if first_ref is not None:
                    return TicketProbe(attempts, "unstable")
                if item is None:
                    if transient_seen:
                        return TicketProbe(attempts, "outage")
                    transient_seen = True
                elif not (
                    item.external_status == "NOT_FOUND"
                    and not item.found
                    and not item.authoritative
                    and item.receipt is None
                ):
                    return TicketProbe(attempts, "unverified")
                # Reserve a full success pair. Never spend the last GET on a singleton.
                if attempts + 2 > max_reads:
                    return TicketProbe(attempts, "read_limit")
                base = (0.05 if item is None else 0.01) * 2 ** (attempts - 1)
                if schedule == "paired" and attempts == 1:
                    # Keep two reads (including both permission checks each) plus
                    # a scheduling margin. Neither read may rely on a past grant.
                    now = loop.time()
                    pair_end_margin = 2 * (now - started) + 0.030
                    target = min(origin + window * 0.55, deadline - pair_end_margin)
                    delay = max(0.0, target - now)
                else:
                    delay = random.uniform(base / 2, base)
                if loop.time() + delay >= deadline:
                    return TicketProbe(attempts, "deadline")
                await asyncio.sleep(delay)
    except TimeoutError:
        return TicketProbe(attempts, "deadline")
    return TicketProbe(attempts, "read_limit")
