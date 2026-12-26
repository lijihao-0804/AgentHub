"""Only the isolated PG runner: production writes with synthetic transport and receipts."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.online.ui_channels import ui_channels
from packages.evaluation.online.voice_channels import voice_channels
from packages.voice.ledger import VoiceLedger
from tests.integration.test_coach_code import _open
from tests.integration.test_coach_interactive import _body, _chunks
from tests.integration.test_coach_presentation import _post, _script
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)
from tests.integration.test_convergence_voice_pg import _revoke, workers

__all__ = ["db_factory", "migrated_database", "workers"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _report(factory, reader, workspace):
    async with factory() as session:
        return await reader(
            session,
            workspace_id=workspace,
            start=datetime(2000, 1, 1, tzinfo=UTC),
            end=datetime(2100, 1, 1, tzinfo=UTC),
        )


async def test_dynamic_receipt_counted_once_across_replay_then_withdrawn(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, _chunks(146))
    async with client:
        path, _ = await _open(client, owner)
        body = _body()
        run, turn, _ = await _post(client, path, owner, body)
        again, repeated, _ = await _post(client, path, owner, body)
        assert (run, turn) == (again, repeated) and len(model.requests) == 1
        status = await client.get(f"{path}/runs/{run}", headers=owner)
        assert status.status_code == 200 and status.json()["presentation_status"] == "delivered"
        async with db_factory() as session:
            workspace = await session.scalar(
                select(AgentRun.workspace_id).where(AgentRun.id == run)
            )
        before = await _report(db_factory, ui_channels, workspace)
        assert before["eligible"] == before["judgeable"] == before["delivered"] == 1
        assert before["sampled"] == before["dispatched"] == 1 and before["lost"] == 0
        assert before["browser_rendered"] is before["human_labels"] is None
        assert (await client.delete(path, headers=owner)).status_code == 204
        after = await _report(db_factory, ui_channels, workspace)
        assert after["revoked"] == 1 and after["eligible"] == after["delivered"] == 0


async def test_voice_disconnect_not_a_grade_or_a_second_sample(workers):
    w = workers
    grant = w.grant
    workspace = w.version.workspace_id
    args = dict(
        workspace_id=workspace,
        subject_id=grant.access.subject_id,
        conversation_id=grant.conversation_id,
        thread_id=grant.thread_id,
        agent_version_id=grant.agent_version_id,
        request_key=grant.request_key,
        profile_hash="a" * 64,
        cap_cny=Decimal("999999"),
        subject_cap_cny=Decimal("1"),
        reserve_cny=Decimal("0.1"),
    )
    ledger = VoiceLedger(w.local)
    turn = await ledger.reserve(**args)
    pending = await _report(w.remote, voice_channels, workspace)
    assert pending["pending"] == 1 and pending["eligible"] == 0
    assert (
        await ledger.finish(
            turn, status="CANCELLED", metrics={"failure_code": "disconnect"}, estimated_cny=None
        )
        == "CANCELLED"
    )
    with pytest.raises(AgentHubError) as error:
        await VoiceLedger(w.remote).reserve(**args)
    assert error.value.code == "VOICE_DUPLICATE"
    report = await _report(w.remote, voice_channels, workspace)
    assert report["eligible"] == report["reservations"] == report["lost"] == 1
    assert report["judgeable"] == 0 and report["sampled"] == 1
    assert report["dispatched"] is None and report["provider_dispatch_unknown"] == 1
    await _revoke(w)
    after = await _report(w.local, voice_channels, workspace)
    assert after["revoked"] == 1 and after["eligible"] == 0
