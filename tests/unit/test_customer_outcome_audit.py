"""The offline audit must reject a plausible reply if the physical state disagrees."""

import asyncio

from packages.tools.actions import ActionExecutionResult, CreateTicketActionExecutor
from scripts.customer_outcome_audit import run


def _matrix():
    return {row["expected"]["name"]: row for row in asyncio.run(run())}


def test_ticket_outcome_matrix():
    rows = _matrix()
    assert len(rows) == 7
    assert all(row["passed"] for row in rows.values()), rows
    assert rows["duplicate"]["calls"] == 2
    assert rows["duplicate"]["attempts"] == rows["duplicate"]["rows"] == 1
    assert rows["invalid_priority"]["attempts"] == rows["other_workspace_only"]["attempts"] == 0
    assert (
        rows["before_commit"]["outcome"]
        == rows["after_commit_read_timeout"]["outcome"]
        == ("UNKNOWN_OUTCOME")
    )
    assert rows["before_commit"]["rows"] == 0
    assert rows["after_commit_read_timeout"]["rows"] == 1
    assert rows["after_commit"]["outcome"] == "SUCCEEDED"


def test_invented_success_cannot_pass(monkeypatch):
    async def invented(*args, **kwargs):
        return ActionExecutionResult.succeeded({"ticket_ref": "invented", "status": "OPEN"})

    monkeypatch.setattr(CreateTicketActionExecutor, "execute", invented)
    row = _matrix()["approved"]
    assert row["outcome"] == "SUCCEEDED" and row["rows"] == 0
    assert not row["passed"]


def test_correct_receipt_with_wrong_stored_priority_fails(monkeypatch):
    original = CreateTicketActionExecutor.execute

    async def changed(self, context, definition, arguments, **kwargs):
        return await original(self, context, definition, {**arguments, "priority": "LOW"}, **kwargs)

    monkeypatch.setattr(CreateTicketActionExecutor, "execute", changed)
    row = _matrix()["approved"]
    assert row["outcome"] == "SUCCEEDED" and row["rows"] == 1
    assert not row["passed"]
