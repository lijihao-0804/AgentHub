"""E25 synthetic ticket transport and durable receipt contract, without PostgreSQL."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from packages.approvals.contracts import ApprovalExecutionStatus, compute_logical_action_id
from packages.approvals.receipt_connector import query_action_receipt
from tests.integration.test_e25_agenthub_runtime import HttpTicketActionExecutor
from tests.support.runtime_recovery_http import RuntimeTicketServer


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["T1", "T2", "T3"])
@pytest.mark.parametrize("drop_reply", [False, True])
async def test_committed_ticket_receipt(tmp_path, capability, drop_reply):
    workspace = uuid4()
    key = compute_logical_action_id(
        workspace_id=workspace,
        run_id=uuid4(),
        tool_revision_id=uuid4(),
        canonical_args_hash="a" * 64,
        proposal_ordinal=0,
    )
    identity = dict(workspace_id=workspace, logical_action_id=key, idempotency_key=key)
    biz = RuntimeTicketServer(tmp_path / "tickets.sqlite").start()
    try:
        async with httpx.AsyncClient(base_url=biz.url, trust_env=False) as client:
            (await client.post("/reset", json={"capability": capability})).raise_for_status()
            if drop_reply:
                (await client.post("/faults", json={"fault": "F3"})).raise_for_status()
        result = await HttpTicketActionExecutor(biz.url).execute(
            SimpleNamespace(workspace_id=str(workspace)),
            None,
            {"customer_ref": "cust", "subject": "synthetic"},
            idempotency_key=key,
        )
        with closing(sqlite3.connect(biz.database)) as db:
            [(ref, stored_workspace, action, stored_key)] = db.execute(
                "SELECT ref, workspace_id, logical_action_id, request_key FROM tickets"
            )
            assert (stored_workspace, action, stored_key) == (str(workspace), key, key)
        if drop_reply:
            assert result.status == "UNKNOWN_OUTCOME"
            assert result.failure_code == "HTTP_RESPONSE_LOST"
        else:
            assert result.status == "SUCCEEDED" and result.data == {"ok": True, "ticket_ref": ref}
        with biz.receipt_reader() as (reader, statuses):
            evidence = await query_action_receipt(reader, **identity)
            if capability == "T3":
                assert statuses == [403]
                assert evidence.verified_conclusion is None and not evidence.authoritative
            else:
                assert evidence.verified_conclusion == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
                assert evidence.receipt == {"ticket_ref": ref}
                for field in identity:
                    other = uuid4() if field == "workspace_id" else str(uuid4())
                    missing = await query_action_receipt(reader, **(identity | {field: other}))
                    assert missing.external_status == "NOT_FOUND"
                    assert not missing.authoritative and missing.verified_conclusion is None
                reread = await query_action_receipt(reader, **identity)
                assert statuses == [200, 404, 404, 404, 200]
                assert reread.verified_conclusion == evidence.verified_conclusion
                assert reread.receipt == evidence.receipt
        with closing(sqlite3.connect(biz.database)) as db:
            assert db.execute("SELECT ref FROM tickets").fetchall() == [(ref,)]
    finally:
        biz.stop()
