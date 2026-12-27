"""Review 27 b27 follow-up. Keep cancellation scope and thread errors distinct."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.support.ticket_cancellation import TicketCancellationService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("found", "code"),
    [(False, "CANCEL_APPROVAL_SCOPE_INVALID"), (True, "CANCEL_APPROVAL_THREAD_INVALID")],
)
async def test_cancel_lookup_classifies_scope_before_thread(found, code):
    workspace = str(uuid4())
    run = NS(id=uuid4(), thread_id=uuid4())
    db = MagicMock()
    db.scalar = AsyncMock(return_value=NS(id=run.id, thread_id=uuid4()) if found else None)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    with pytest.raises(ValueError, match=f"^{code}$"):
        await TicketCancellationService(factory).cancel(
            context=NS(workspace_id=workspace, user_id=str(uuid4())),
            run=run,
            current_approval_id=uuid4(),
            intent=NS(
                workspace_id=workspace,
                run_id=str(run.id),
                thread_id=str(run.thread_id),
                ticket_ref="T-1",
            ),
            arguments={"ticket_ref": "T-1", "reason": "test"},
            idempotency_key="test",
            definition=NS(),
        )
    db.scalar.assert_awaited_once()
    lookup = str(db.scalar.await_args.args[0])
    assert "created_by =" in lookup and "workspace_id =" in lookup and "FOR UPDATE" in lookup
