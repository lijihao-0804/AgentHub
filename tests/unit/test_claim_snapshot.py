"""Paired read-only approval lookup must not span two different claim snapshots."""

from datetime import timedelta
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_paired_ticket_policy import Case


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["first_read", "final_lock"])
@pytest.mark.parametrize("change", ["arguments", "revision", "dispatch", "claim", "version"])
async def test_paired_rejects_claim_drift(monkeypatch, point, change):
    c = Case(monkeypatch)
    c.row.tool_revision_id = uuid4()

    def drift():
        if change == "arguments":
            c.row.canonical_arguments = {"subject": "changed"}
            c.row.canonical_args_hash = canonical_json_hash(c.row.canonical_arguments)
        elif change == "revision":
            c.row.tool_revision_id = uuid4()
        elif change == "dispatch":
            c.row.dispatch_started_at += timedelta(microseconds=1)
        elif change == "claim":
            c.row.claimed_at -= timedelta(microseconds=1)
        elif change == "version":
            c.run.agent_version_id = c.row.agent_version_id = uuid4()

    if point == "first_read":
        original = c.ledger.query_ticket

        async def changed(**identity):
            result = await original(**identity)
            if len(c.ledger.calls) == 1:
                drift()
            return result

        monkeypatch.setattr(c.ledger, "query_ticket", changed)
    else:
        c.on_final = drift
    with pytest.raises(AgentHubError) as exc:
        await c.reconcile()
    assert (exc.value.code, exc.value.status_code) == ("ACTION_CLAIM_CHANGED", 409)
    assert len(c.ledger.calls) == (1 if point == "first_read" else 2)
    assert c.row.execution_status == "UNKNOWN_OUTCOME" and c.row.safe_result is None
    assert c.row.execution_attempt_count == 1 and c.run.status == "NEEDS_ATTENTION"
    c.session.commit.assert_not_awaited()
    c.close.assert_not_awaited()
    c.audit.assert_not_called()
