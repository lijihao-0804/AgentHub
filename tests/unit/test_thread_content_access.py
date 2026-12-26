"""Offline role transitions across thread metadata, token replay and summary reads."""

from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime.models import AgentRun
from packages.control_plane.rbac import resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.threads.service import ThreadService
from packages.threads.summary_eligibility import SummaryEligibilityService
from packages.threads.summary_review_service import SummaryReviewService


def _context(workspace, role):
    return SimpleNamespace(
        workspace_id=str(workspace), permissions=resolve_permissions("MEMBER", role)
    )


@pytest.fixture
def history():
    workspace, thread, turn, run, version = (uuid4() for _ in range(5))
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE coach_bindings (thread_id PRIMARY KEY, revoked_at)")
        db.exec_driver_sql("CREATE TABLE coach_requests (thread_id)")
        db.exec_driver_sql(
            "CREATE TABLE agent_threads (id, workspace_id, agent_id, title, kind, created_by,"
            "created_at DEFAULT CURRENT_TIMESTAMP, updated_at DEFAULT CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            "INSERT INTO agent_threads (id,workspace_id,agent_id,title,kind,created_by)"
            " VALUES (?,?,?,'private prompt','general',?)",
            (thread.hex, workspace.hex, uuid4().hex, uuid4().hex),
        )
        db.exec_driver_sql(
            "CREATE TABLE thread_turns (id,workspace_id,thread_id,sequence,user_input,"
            "agent_run_id,agent_version_id,client_token,input_hash,legacy_recovery_required,"
            "created_at DEFAULT CURRENT_TIMESTAMP)"
        )
        db.exec_driver_sql(
            "INSERT INTO thread_turns VALUES (?,?,?,1,'private prompt',?,?,'private key',?,0,"
            "CURRENT_TIMESTAMP)",
            (
                turn.hex,
                workspace.hex,
                thread.hex,
                run.hex,
                version.hex,
                sha256(b"private prompt").hexdigest(),
            ),
        )
        columns = ", ".join(f'"{column.name}"' for column in AgentRun.__table__.columns)
        db.exec_driver_sql(f"CREATE TABLE agent_runs ({columns})")
        db.exec_driver_sql(
            "INSERT INTO agent_runs (id,workspace_id,thread_id,thread_turn_id,agent_version_id,"
            "input_text,final_output,status) VALUES (?,?,?,?,?,'private prompt',"
            "'private answer','SUCCEEDED')",
            (run.hex, workspace.hex, thread.hex, turn.hex, version.hex),
        )

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:
            yield SimpleNamespace(
                scalar=AsyncMock(wraps=session.scalar),
                scalars=AsyncMock(wraps=session.scalars),
                execute=AsyncMock(wraps=session.execute),
                expunge=session.expunge,
            )

    yield ThreadService(sessions), workspace, thread, engine
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["VIEWER", "APPROVER", "RECONCILER", "RELEASE_MANAGER"])
async def test_downgrade_keeps_metadata_only_and_blocks_replay(history, role):
    service, workspace, thread, _ = history
    reader = _context(workspace, role)
    writer = _context(workspace, "DEVELOPER")
    for ctx in (writer, reader, writer):
        [item] = await service.list_threads(ctx, include_turn_count=True)
        assert item.turn_count == 1
        assert item.title == (await service.get_thread(ctx, thread)).title
        [turn] = await service.list_turns(ctx, thread)
        [(detail, run, _)] = await service.turn_summaries(ctx, thread)
        assert turn.id == detail.id and run.status == "SUCCEEDED"
        if ctx is reader:
            assert "private" not in item.title
            for row in (turn, detail):
                assert row.user_input is row.client_token is row.input_hash is None
            assert run.input_text is run.final_output is None
            for body in ("private prompt", "other"):
                with pytest.raises(AgentHubError) as denied:
                    await service.token_turn(ctx, thread, "private key", user_input=body)
                assert denied.value.status_code == 403
        else:
            assert item.title == turn.user_input == detail.user_input == "private prompt"
            assert run.final_output == "private answer"
            replay = await service.token_turn(
                ctx, thread, "private key", user_input=turn.user_input
            )
            assert replay.id == turn.id


@pytest.mark.asyncio
async def test_foreign_workspace_and_inconsistent_run_are_not_replayed(history):
    service, workspace, thread, engine = history
    foreign = _context(uuid4(), "DEVELOPER")
    assert await service.list_threads(foreign) == []
    for operation in (service.get_thread, service.list_turns, service.turn_summaries):
        with pytest.raises(AgentHubError) as denied:
            await operation(foreign, thread)
        assert denied.value.status_code == 404
    with pytest.raises(AgentHubError) as denied:
        await service.token_turn(foreign, thread, "private key", user_input="private prompt")
    assert denied.value.status_code == 404
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE agent_runs SET thread_id=?", (uuid4().hex,))
    [(turn, run, _)] = await service.turn_summaries(_context(workspace, "DEVELOPER"), thread)
    assert turn.sequence == 1 and run is None


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["VIEWER", "DEVELOPER"])
async def test_recheck_membership_before_summary_source_and_cached_excerpt(role):
    common = dict(workspace_id=uuid4(), thread_id=uuid4(), actor_id=uuid4())
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(organization_id=uuid4())
    memberships = [SimpleNamespace(role="MEMBER"), SimpleNamespace(role=role)]
    session.scalar.side_effect = memberships
    service = SummaryEligibilityService(None)
    source = SimpleNamespace(turn_id=uuid4(), run_id=uuid4())
    turn = SimpleNamespace(evidence_registry={}, messages=[])
    service._load_source = AsyncMock(return_value=(source, turn, "identity"))
    with_source = dict(trigger_run_id=uuid4(), source_id="private")
    if role == "VIEWER":
        with pytest.raises(AgentHubError) as denied:
            await service.check_in_session(session, **common, **with_source)
        assert denied.value.status_code == 403
        service._load_source.assert_not_awaited()
    else:
        review = SimpleNamespace(
            reviewed_by=uuid4(), decision="ELIGIBLE", reason_code="OK", id=uuid4()
        )
        session.scalar.side_effect = memberships + [review, SimpleNamespace(role="ADMIN"), None]
        result = await service.check_in_session(session, **common, **with_source)
        assert result.review_id == review.id
        service._load_source.assert_awaited_once()
    record = SimpleNamespace(source_count=1, excerpt_count=1)
    session.scalar.side_effect = memberships + [record]
    session.scalars.side_effect = [[source], ["private excerpt"]]
    read = SummaryReviewService(None)._load_exact_review(
        session, **common, review_id=uuid4(), revision=1
    )
    if role == "VIEWER":
        with pytest.raises(AgentHubError) as error:
            await read
        assert error.value.code == "SUMMARY_REVIEW_PERMISSION_REVOKED"
        session.scalars.assert_not_awaited()
    else:
        assert await read == (record, (source,), ("private excerpt",))
