"""Unit tests for the read-only receipt query connector."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from packages.approvals.receipt_connector import LocalMcpReceiptConnector


def _query(connector, idem: str):
    return asyncio.run(
        connector.query(workspace_id=uuid4(), logical_action_id="la-1", idempotency_key=idem)
    )


def test_found_receipt_is_returned_read_only() -> None:
    connector = LocalMcpReceiptConnector()
    connector.register("idem-1", external_status="SUCCEEDED", receipt={"refund_ref": "REF-1"})
    evidence = _query(connector, "idem-1")
    assert evidence.found is True
    assert evidence.external_status == "SUCCEEDED"
    assert evidence.receipt == {"refund_ref": "REF-1"}
    assert evidence.logical_action_id == "la-1"
    # Querying again mutates nothing.
    again = _query(connector, "idem-1")
    assert again.receipt == {"refund_ref": "REF-1"}


def test_unknown_idempotency_key_is_not_found() -> None:
    connector = LocalMcpReceiptConnector()
    evidence = _query(connector, "missing")
    assert evidence.found is False
    assert evidence.external_status == "NOT_FOUND"
    assert evidence.receipt is None


def test_reset_clears_the_demo_store() -> None:
    connector = LocalMcpReceiptConnector()
    connector.register("idem-x", external_status="SUCCEEDED")
    connector.reset()
    assert _query(connector, "idem-x").found is False
