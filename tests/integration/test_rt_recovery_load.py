"""Synthetic RT recovery load. Requires an exclusive, bootstrapped test database."""

import asyncio
from datetime import UTC, datetime, timedelta
from math import ceil
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.graph.execution_lease import run_execution_lease
from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.evaluation.approval_adapter import ApprovalEvidence
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_rt04_wait_deadline import _age, _failed, _worker
from tests.integration.test_rt06_approval_round import _approve, _load, _round

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


def _report(label, samples):
    values = sorted(samples)
    print(
        label,
        len(values),
        "p50/p95/p99 ms",
        [round(1000 * values[ceil(len(values) * p) - 1], 2) for p in (0.5, 0.95, 0.99)],
    )


async def test_direct_deadline(db_factory):
    case = await _round(db_factory, wall=60)
    await _approve(case)
    await _age(case)
    await _worker(case).reconcile_run(case.ctx, case.run_id, checkpoint_exists=True)
    run, _, tickets = await _load(case)
    assert run.failure_code == "AGENT_WALL_TIMEOUT" and not run.resume_pending
    assert not tickets and len(await _failed(case)) == 1


async def test_lease_claimant_fences_unconfirmed_write(db_factory):
    case = await _round(db_factory)
    await _approve(case)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        run.status = "RUNNING"
        run.resume_pending = True
        run.execution_owner = uuid4().hex
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        (await session.get(Approval, case.ids[0])).execution_status = "CLAIMED"
    async with run_execution_lease(
        db_factory, run.workspace_id, run.id, allowed_statuses={"RUNNING"}
    ) as token:
        assert token is None
    run, rows, tickets = await _load(case)
    assert rows[0].execution_status == "UNKNOWN_OUTCOME"
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
    assert not tickets and len(await _failed(case)) == 1


async def test_deadlines_progress_under_lease_backlog(db_factory):
    waits = [await _round(db_factory, wall=60) for _ in range(6)]
    lost = [(await seed_run(db_factory))[1].id for _ in range(36)]
    for case in waits:
        await _age(case)
    async with db_factory.begin() as session:
        for run in await session.scalars(select(AgentRun).where(AgentRun.id.in_(lost))):
            run.execution_owner = uuid4().hex
            run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    samples = []

    async def beat():
        start = perf_counter()
        worker = _worker(*waits, extra_run_ids=lost)
        stats = await worker.reconcile_candidates(batch_size=4)
        samples.append(perf_counter() - start)
        assert stats["errors"] == 0 and stats["scanned"] <= 4

    start = perf_counter()
    for wave in range(4):
        await asyncio.gather(*(beat() for _ in range(3)))
        async with db_factory() as session:
            remaining = list(
                await session.scalars(
                    select(AgentRun.id).where(
                        AgentRun.id.in_(lost), AgentRun.execution_owner.is_not(None)
                    )
                )
            )
            failed = list(
                await session.scalars(
                    select(AgentRun.id).where(
                        AgentRun.id.in_([case.run_id for case in waits]),
                        AgentRun.status == "FAILED",
                    )
                )
            )
        print(
            "wave",
            wave + 1,
            "ms",
            round((perf_counter() - start) * 1000, 2),
            "lost left",
            len(remaining),
            "timeouts",
            len(failed),
        )
        if wave == 0:
            assert failed and len(remaining) < len(lost)
    assert not remaining and len(failed) == len(waits)
    for case in waits:
        assert len(await _failed(case)) == 1 and not (await _load(case))[2]
    _report("beat", samples)


async def test_only_loopback_tls_notification_and_read_slots(db_factory, tmp_path, monkeypatch):
    import hashlib
    import hmac
    import json
    import secrets

    import httpx
    import httpx2

    from apps.api.receipt_connectors import HttpsReceiptConnector, _read_receipt
    from packages.approvals import notifications
    from packages.approvals.receipt_connector import ledger_evidence
    from packages.mcp import client, security
    from packages.tools.contracts import ToolResult
    from tests.unit.test_provider_http_pooling import _tls
    from tests.unit.test_rt01_runtime_reads import _reads

    case = await _round(db_factory)
    run, _, _ = await _load(case)
    async with db_factory.begin() as session:
        row = await session.get(Approval, run.waiting_approval_id)
        row.notification_status = "QUEUED"

    posts, gets, durations = [], [], []
    active = peak = 0
    key = secrets.token_bytes(32)

    async def serve(reader, writer):
        nonlocal active, peak
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:] if line)}
            method, path, _ = lines[0].split()
            if method == "POST":
                body = await reader.readexactly(int(headers["content-length"]))
                posts.append((headers, body))
                # Lost acknowledgement after durable acceptance.
                return
            active += 1
            peak = max(active, peak)
            ident = path.split("/")[-1]
            gets.append(ident)
            await asyncio.sleep(0.025)
            active -= 1
            data = json.dumps(
                dict(
                    workspace_id=str(run.workspace_id),
                    logical_action_id=ident,
                    idempotency_key=ident,
                    found=True,
                    status="SUCCEEDED",
                    receipt={"ref": ident},
                )
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Connection: close\r\nContent-Length: "
                + str(len(data)).encode()
                + b"\r\n\r\n"
                + data
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=_tls(tmp_path, monkeypatch))
    async with server:
        url = f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        endpoint = security.parse_endpoint_url(url)
        hook = notifications.ApprovalWebhook(run.workspace_id, endpoint, key)
        with pytest.raises(ValueError, match="Forbidden"):
            HttpsReceiptConnector(url)
        with pytest.raises(client.McpRemoteError):
            await notifications._send(hook, b"{}", uuid4())
        assert not posts and not gets

        # Production rejects loopback. Exercise the existing private transport
        # option only for this exact test socket, trusting only our temporary CA
        # in addition to the standard roots. Never change production settings.
        pinned = client._PinnedAsyncHTTPTransport

        def local(target, *, observation, allow_private_targets):
            assert target == endpoint and not allow_private_targets
            return pinned(target, observation=observation, allow_private_targets=True)

        monkeypatch.setattr(client, "_PinnedAsyncHTTPTransport", local)
        monkeypatch.setattr(httpx2, "create_ssl_context", httpx.create_ssl_context)
        tls = httpx.create_ssl_context(verify=True, trust_env=False)
        transport = httpx.AsyncHTTPTransport
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: transport(verify=tls, **kw))
        start = perf_counter()
        await asyncio.gather(
            *(
                notifications.deliver_notifications(
                    db_factory, hook, approval_evidence=ApprovalEvidence()
                )
                for _ in range(4)
            )
        )
        print("webhook race ms", round(1000 * (perf_counter() - start), 2))
        await notifications.deliver_notifications(
            db_factory, hook, approval_evidence=ApprovalEvidence()
        )
        ((headers, body),) = posts
        stamp = headers["x-agenthub-timestamp"]
        signature = hmac.new(key, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        assert headers["x-agenthub-signature"] == "sha256=" + signature
        assert headers["idempotency-key"] == str(row.id) == json.loads(body)["approval_id"]
        _, rows, tickets = await _load(case)
        assert rows[0].notification_status == "UNKNOWN_OUTCOME" and not tickets

        async def execute(_, call):
            ident = call["tool_call_id"]
            start = perf_counter()
            addresses = await security.authorize_endpoint(endpoint, allow_private_targets=True)
            assert addresses == ("127.0.0.1",)
            data = await _read_receipt(httpx.Request("GET", url + "/receipts/" + ident))
            evidence = ledger_evidence(
                data, workspace_id=run.workspace_id, logical_action_id=ident, idempotency_key=ident
            )
            durations.append(perf_counter() - start)
            return ToolResult.success(str(evidence.verified_conclusion))

        start = perf_counter()
        for _ in range(6):
            graph, state = _reads()
            graph._execute_published_read = execute
            state.update(await graph.tool_proposal(state))
            state.update(await graph.policy(state))
            state.update(await graph.read_execute(state))
            delivered = (await graph.observation(state))["messages"][-4:]
            assert [m.tool_call_id for m in delivered] == [f"id{i}" for i in range(4)]
            assert all("CONFIRMED_SUCCEEDED" in m.content for m in delivered)
        assert len(gets) == len(durations) == 24 and peak == 2
        print("read/s", round(24 / (perf_counter() - start), 2))
        _report("GET", durations)


async def test_concurrent_lost_responses_at_wall(db_factory):
    from tests.integration.test_rt06_approval_round import _restart

    cases = [await _round(db_factory, wall=60) for _ in range(4)]
    await asyncio.gather(*(_approve(case) for case in cases))
    sent = []
    ready = asyncio.Barrier(len(cases))

    async def resume(case):
        execute = case.service.action_runtime.execute

        async def lose_response(*args, **kwargs):
            result = await execute(*args, **kwargs)
            assert result.status.value == "SUCCEEDED"
            sent.append(kwargs["idempotency_key"])
            await ready.wait()
            await asyncio.Event().wait()

        case.service.action_runtime.execute = lose_response
        result = await case.service.resume(case.ctx, run_id=case.run_id, approval_id=case.ids[0])
        assert result.status == "NEEDS_ATTENTION"
        return (datetime.now(UTC) - deadline).total_seconds()

    # Synchronize remaining budget after seeding. Let real wall clocks expire.
    async with db_factory.begin() as session:
        runs = list(
            await session.scalars(
                select(AgentRun).where(AgentRun.id.in_([case.run_id for case in cases]))
            )
        )
        deadline = datetime.now(UTC) + timedelta(seconds=6)
        for run in runs:
            run.started_at = deadline - timedelta(seconds=60)
    async with asyncio.timeout(20):
        delays = await asyncio.gather(*(resume(case) for case in cases))
    assert min(delays) >= 0 and len(sent) == len(set(sent)) == len(cases)
    for case in cases:
        assert (await _restart(case)).status == "NEEDS_ATTENTION"
        run, rows, tickets = await _load(case)
        assert [r.execution_status for r in rows] == ["UNKNOWN_OUTCOME", "NOT_STARTED"]
        assert len(tickets) == 1 and tickets[0].idempotency_key == rows[0].logical_action_id
        assert not run.execution_owner and not run.resume_pending
    _report("wall overrun", delays)
