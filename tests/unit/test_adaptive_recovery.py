"""Read-only recovery boundaries. Synthetic data, no remote connections."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from apps.api.app import create_app
from apps.api.receipt_connectors import configure_receipt_connectors
from apps.api.routes import approvals
from packages.agent_runtime.night_recovery import verify_ticket_adaptive
from packages.approvals import service
from packages.approvals.receipt_connector import (
    LedgerTemporarilyUnavailable,
    WorkspaceReceiptConnector,
    ledger_evidence,
)
from packages.control_plane.rbac import RECONCILE_ACTION, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.mcp import security

REF = "T-" + "a" * 32


class Ledger:
    def __init__(self, *modes):
        self.modes = iter(modes)
        self.calls = 0

    async def query(self, **identity):
        self.calls += 1
        mode = next(self.modes)
        if mode == "missing":
            return ledger_evidence(None, **identity)
        if mode == "busy":
            raise LedgerTemporarilyUnavailable
        if mode == "error":
            raise TimeoutError
        if mode == "stalled":
            await asyncio.sleep(10)
        if mode == "cancel":
            raise asyncio.CancelledError
        body = dict(identity, found=True, status="SUCCEEDED", receipt={"ticket_ref": REF})
        body["workspace_id"] = str(identity["workspace_id"])
        if mode == "wrong":
            body["workspace_id"] = str(uuid4())
        if mode == "negative":
            body["status"] = "NOT_EXECUTED"
        if mode == "different":
            body["receipt"] = {"ticket_ref": "T-" + "b" * 32}
        if mode == "extra":
            body["receipt"]["refs"] = [REF, "other"]
        if mode == "bad":
            body["receipt"] = {"ticket_ref": REF + " "}
        evidence = ledger_evidence(body, **identity)
        if mode == "demo":
            return replace(evidence, source="local-mcp-demo")
        if mode == "wrong_key":
            return replace(evidence, idempotency_key="other")
        if mode == "not_authoritative":
            return replace(evidence, authoritative=False)
        return evidence


async def verify(reader, permitted=lambda: True, **limits):
    return await verify_ticket_adaptive(
        reader,
        workspace_id=uuid4(),
        logical_action_id="logical",
        idempotency_key="key",
        permitted=permitted,
        **limits,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "modes,count,reason",
    [
        ("ok ok", 2, "verified"),
        ("missing missing ok ok", 4, "verified"),
        ("busy ok ok", 3, "verified"),
        ("busy busy ok ok", 2, "outage"),
        ("missing missing missing ok", 3, "read_limit"),
        ("ok missing ok ok", 2, "unstable"),
        ("ok busy ok ok", 2, "unstable"),
        ("ok different ok ok", 2, "conflict"),
        ("ok negative", 2, "unstable"),
        ("demo ok", 1, "unverified"),
        ("wrong_key ok", 1, "unverified"),
        ("wrong ok", 1, "unverified"),
        ("not_authoritative ok", 1, "unverified"),
        ("negative ok", 1, "unverified"),
        ("error ok", 1, "unverified"),
        ("bad ok", 1, "invalid_ticket"),
        ("extra ok", 1, "invalid_ticket"),
    ],
)
async def test_probe(modes, count, reason):
    reader = Ledger(*modes.split())
    result = await verify(reader)
    assert result.reason == reason
    assert result.attempts == reader.calls == count
    assert result.ticket_ref == (REF if reason == "verified" else None)
    if reason != "verified":
        assert result.evidence is None


@pytest.mark.asyncio
async def test_budget_grants_and_cancellation():
    reader = Ledger("ok", "ok")
    for limits in [
        {"timeout_ms": True},
        {"timeout_ms": 5001},
        {"timeout_ms": 0},
        {"max_reads": False},
        {"max_reads": 7},
        {"max_reads": 1},
        {"max_reads": 2.0},
    ]:
        with pytest.raises(ValueError):
            await verify(reader, **limits)
    assert (await verify(reader, permitted=lambda: 1)).reason == "denied"
    assert (await verify(WorkspaceReceiptConnector({uuid4(): reader}))).reason == "no_reader"
    assert reader.calls == 0
    assert (await verify(Ledger("missing", "ok"), max_reads=2)).attempts == 1
    assert (await verify(Ledger("stalled"), timeout_ms=20)).reason == "deadline"
    assert (await verify(Ledger("ok", "stalled"), timeout_ms=20)).evidence is None
    with pytest.raises(asyncio.CancelledError):
        await verify(Ledger("cancel"))


@pytest.mark.asyncio
async def test_confirmation_cannot_be_rewritten_during_auth():
    class SharedReader(Ledger):
        async def query(self, **identity):
            value = await super().query(**identity)
            self.pending = value.receipt
            return value

    reader = SharedReader("ok", "different")

    async def permitted():
        if reader.calls == 2:
            reader.pending["ticket_ref"] = REF
        return True

    assert (await verify(reader, permitted)).reason == "conflict"


@pytest.mark.asyncio
async def test_authorization_deadline_and_exact_read_limit():
    async def stalled():
        await asyncio.sleep(10)
        return True

    stopped = await verify(Ledger("ok"), stalled, timeout_ms=20)
    assert stopped.reason == "deadline" and stopped.attempts == 0
    limit = await verify(Ledger(*(["missing"] * 4 + ["ok", "ok"])), max_reads=6)
    assert limit.ticket_ref == REF and limit.attempts == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_at", range(1, 7))
async def test_revocation_every_gate(revoke_at):
    calls = 0

    async def permitted():
        nonlocal calls
        calls += 1
        return calls != revoke_at

    result = await verify(Ledger("missing", "ok", "ok"), permitted)
    assert result.reason == "denied" and result.attempts == revoke_at // 2
    assert result.evidence is None and calls == revoke_at


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoke", "change", "duplicate"])
async def test_second_process_commits_between_reads(tmp_path, change):
    """Independent SQLite writer and read-only connections, no timing race."""
    path = tmp_path / "authority.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE grants (allowed INTEGER)")
        db.execute("INSERT INTO grants VALUES (1)")
        db.execute("CREATE TABLE ledger (ref TEXT)")
        db.execute("INSERT INTO ledger VALUES (?)", (REF,))

    def read(sql):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql).fetchall()

    sql = {
        "revoke": "UPDATE grants SET allowed=0",
        "change": "UPDATE ledger SET ref='T-" + "c" * 32 + "'",
        "duplicate": "INSERT INTO ledger SELECT ref FROM ledger",
    }[change]

    class Reader:
        calls = 0
        exit_code = None

        async def query(self, **identity):
            self.calls += 1
            if self.calls == 2:
                child = await asyncio.to_thread(
                    subprocess.run,
                    [
                        sys.executable,
                        "-IB",
                        "-c",
                        "import sys,sqlite3; db=sqlite3.connect(sys.argv[1]); "
                        "db.execute(sys.argv[2]); db.commit(); db.close()",
                        str(path),
                        sql,
                    ],
                    timeout=4,
                )
                self.exit_code = child.returncode
            rows = read("SELECT ref FROM ledger")
            if len(rows) != 1:
                raise ValueError("Non-unique ledger entry")
            body = dict(
                identity, found=True, status="SUCCEEDED", receipt={"ticket_ref": rows[0][0]}
            )
            body["workspace_id"] = str(identity["workspace_id"])
            return ledger_evidence(body, **identity)

    reader = Reader()
    result = await verify(
        reader, lambda: read("SELECT allowed FROM grants") == [(1,)], timeout_ms=5000
    )
    assert reader.exit_code == 0
    assert reader.calls == 2 and result.evidence is None
    assert (
        result.reason
        == {"revoke": "denied", "change": "conflict", "duplicate": "unverified"}[change]
    )
    assert read("SELECT count(*) FROM ledger") == [(2 if change == "duplicate" else 1,)]


def test_no_implicit_endpoint():
    with pytest.raises(ValueError, match="HTTPS ledger"):
        configure_receipt_connectors(
            SimpleNamespace(
                state=SimpleNamespace(
                    settings=SimpleNamespace(
                        adaptive_ticket_workspaces={uuid4()}, receipt_endpoints={}
                    )
                )
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,count,status,verified",
    [
        ("disabled", 1, 200, False),
        ("lag", 4, 200, True),
        ("busy", 3, 200, True),
        ("retry_after", 1, 200, False),
        ("denied", 1, 200, False),
        ("ambiguous", 1, 200, False),
        ("revoke", 2, 403, False),
        ("lose_read", 1, 403, False),
        ("rebound", 1, 409, False),
        ("deadline", 1, 504, False),
        ("resolved", 2, 409, False),
        ("unclaimed", 0, 409, False),
    ],
)
async def test_real_route_and_service(monkeypatch, scenario, count, status, verified):
    workspace, actor, approval_id, version, run_id = (uuid4() for _ in range(5))
    settings = Settings(testing=True, _env_file=None).model_copy(
        update={
            "receipt_endpoints": {workspace: "https://tickets.example.invalid"},
            "adaptive_ticket_workspaces": frozenset()
            if scenario == "disabled"
            else frozenset({workspace}),
        }
    )
    app = create_app(settings)
    configure_receipt_connectors(app)
    context = SimpleNamespace(
        workspace_id=str(workspace),
        user_id=str(actor),
        permissions=frozenset({WORKSPACE_READ, RECONCILE_ACTION}),
    )
    app.dependency_overrides[approvals.get_workspace_context] = lambda: context
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=run_id,
        workspace_id=workspace,
        status="NEEDS_ATTENTION",
        created_by=actor,
        agent_version_id=version,
    )
    row = SimpleNamespace(
        workspace_id=workspace,
        execution_status="UNKNOWN_OUTCOME",
        logical_action_id="action",
        idempotency_key="action",
        run_id=run_id,
        agent_version_id=version,
        requested_by=actor,
        tool_identity="create_ticket",
        decision_status="APPROVED",
        canonical_arguments={},
        canonical_args_hash=canonical_json_hash({}),
        claimed_at=now,
        dispatch_started_at=None if scenario == "unclaimed" else now,
        execution_attempt_count=1,
    )
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.scalar = AsyncMock(
        side_effect=lambda stmt: (
            run if stmt.column_descriptions[0]["entity"] is service.AgentRun else row
        )
    )
    app.state.db_session_factory = factory
    calls = []

    async def grants(*_):
        if scenario == "deadline" and calls:
            raise TimeoutError
        if scenario == "lose_read" and calls:
            return frozenset({RECONCILE_ACTION})
        if scenario == "revoke" and len(calls) == 2:
            return frozenset()
        return context.permissions

    async def exchange(request):
        calls.append(request)
        code = 200
        headers = {"Content-Type": "application/json"}
        if scenario in ("disabled", "lag") and len(calls) <= 2:
            code = 404
        if scenario in ("busy", "retry_after") and len(calls) == 1:
            code = 503
            if scenario == "retry_after":
                headers["Retry-After"] = "60"
        if scenario == "denied":
            code = 403
        if scenario == "resolved" and len(calls) == 2:
            row.execution_status = "CONFIRMED_SUCCEEDED"
        if scenario == "rebound":
            row.logical_action_id = row.idempotency_key = "changed"
        body = dict(
            workspace_id=str(workspace),
            logical_action_id="action",
            idempotency_key="action",
            found=True,
            status="SUCCEEDED",
            receipt={"ticket_ref": REF},
        )
        if scenario == "ambiguous":
            body["count"] = 2
        return httpx.Response(
            code, headers=headers, stream=httpx.ByteStream(json.dumps(body).encode())
        )

    monkeypatch.setattr(service, "locked_actor_permissions", grants)
    monkeypatch.setattr(security, "_default_resolver", AsyncMock(return_value=("8.8.8.8",)))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(exchange))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/api/v1/workspaces/{workspace}/approvals/{approval_id}/external-receipt"
        )
    assert response.status_code == status, response.text
    assert len(calls) == count and all(r.method == "GET" for r in calls)
    assert all(
        r.headers.get("Cache-Control") == (None if scenario == "disabled" else "no-cache, no-store")
        for r in calls
    )
    if status == 200:
        assert response.json()["verified_conclusion"] == (
            "CONFIRMED_SUCCEEDED" if verified else None
        )
        assert response.json()["receipt"] == ({"ticket_ref": REF} if verified else None)
    session.commit.assert_not_called()
    assert run.status == "NEEDS_ATTENTION"
    if scenario != "resolved":
        assert row.execution_status == "UNKNOWN_OUTCOME"
