"""MEM-05 periodic governance. No live database, Redis or Celery broker."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from apps.worker import workspace_rls
from apps.worker.celery_app import create_celery_app
from apps.worker.tasks import memory_governance as job
from packages.core.config import settings
from packages.core.workspace_rls import verified_workspace_scope
from packages.memory.store import ACTIVE, SUPERSEDED

TASK = "agenthub.govern_workspace_memories"


def config(*workspaces):
    return settings.Settings(
        _env_file=None, redis_url="memory://", testing=True, memory_governance_workspaces=workspaces
    )


def sql(stmt):
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_beat_off_by_default_and_scoped_expiring_jobs(monkeypatch):
    monkeypatch.delenv("AGENTHUB_MEMORY_GOVERNANCE_WORKSPACES", raising=False)
    disabled = settings.Settings(_env_file=None, testing=True, redis_url="memory://")
    assert not disabled.memory_governance_workspaces
    assert not any(
        entry["task"] == TASK for entry in create_celery_app(disabled).conf.beat_schedule.values()
    )
    a, b = uuid4(), uuid4()
    monkeypatch.setenv("AGENTHUB_MEMORY_GOVERNANCE_WORKSPACES", f'["{a}","{a}","{b}"]')
    enabled = settings.Settings(_env_file=None, testing=True, redis_url="memory://")
    app = create_celery_app(enabled)
    assert job.__name__ in app.conf.include
    assert TASK == job.govern_workspace_memories.name
    entries = [v for v in app.conf.beat_schedule.values() if v["task"] == TASK]
    assert len(entries) == 2
    assert {entry["args"] for entry in entries} == {(str(a),), (str(b),)}
    assert all(e["options"]["expires"] == e["schedule"] == 900 for e in entries)
    for bad in (0, 101):
        with pytest.raises(ValidationError):
            settings.Settings(_env_file=None, memory_governance_batch_size=bad)


@pytest.mark.asyncio
async def test_disabled_or_removed_job_stops_before_runtime_and_role_lookup(monkeypatch):
    disabled = config()
    monkeypatch.setattr(job, "get_settings", lambda: disabled)
    monkeypatch.setattr(settings, "get_settings", lambda: disabled)
    dispatch = MagicMock()
    monkeypatch.setattr(job, "run_in_worker_runtime", dispatch)
    wid = str(uuid4())
    job.govern_workspace_memories.run(wid)
    dispatch.assert_not_called()
    assert TASK not in workspace_rls._MAINTENANCE
    with pytest.raises(RuntimeError, match="disabled"):
        await workspace_rls._owner(None, TASK, {"workspace_id": wid})


@pytest.mark.asyncio
async def test_enabled_dispatch_checks_persisted_owner_scopes_factory_and_closes_redis(monkeypatch):
    wid = uuid4()
    enabled = config(wid)
    monkeypatch.setattr(settings, "get_settings", lambda: enabled)
    monkeypatch.setattr(job, "get_settings", lambda: enabled)
    control = MagicMock()
    session = AsyncMock()
    control.return_value.__aenter__.return_value = session
    result = MagicMock()
    session.execute.return_value = result
    for invalid in (None, uuid4()):
        result.scalar_one_or_none.return_value = invalid
        with pytest.raises(RuntimeError, match="ownership"):
            await workspace_rls._owner(control, TASK, {"workspace_id": str(wid)})
    result.scalar_one_or_none.return_value = wid
    roles = SimpleNamespace(control=control, maintenance=object())
    tenant = object()
    task = SimpleNamespace(
        name=TASK,
        run=job.govern_workspace_memories.run,
        request=SimpleNamespace(args=(str(wid),), kwargs={}),
    )
    monkeypatch.setattr(
        workspace_rls, "current_task", SimpleNamespace(_get_current_object=lambda: task)
    )
    redis = AsyncMock()
    redis.__aenter__.return_value = redis
    monkeypatch.setattr(job.redis_asyncio, "from_url", MagicMock(return_value=redis))
    dispatch = MagicMock()
    monkeypatch.setattr(job, "run_in_worker_runtime", dispatch)

    async def check(factory, client, workspace, *, limit):
        assert factory is tenant and client is redis and workspace == wid
        assert limit == enabled.memory_governance_batch_size
        with (
            pytest.raises(RuntimeError, match="switch workspace"),
            verified_workspace_scope(uuid4()),
        ):
            pytest.fail("unscoped dispatcher")
        raise LookupError("owner discovery failed")

    monkeypatch.setattr(job, "govern_page", check)
    job.govern_workspace_memories.run(str(wid))
    dispatch.assert_called_once()
    operation = dispatch.call_args.args[0]
    with pytest.raises(LookupError):
        await workspace_rls.WorkerRoles.run(roles, operation, tenant)
    redis.__aexit__.assert_awaited_once()
    with verified_workspace_scope(uuid4()):
        pass


class Cursor:
    def __init__(self):
        self.positions = {}

    async def get(self, key):
        return self.positions.get(key)

    async def eval(self, script, n, key, before, after):
        assert n == 1 and script == job._ADVANCE
        if self.positions.get(key, "") != before:
            return 0
        if after:
            self.positions[key] = after
        else:
            self.positions.pop(key, None)
        return 1


def pages(*results):
    session = AsyncMock()
    session.execute.side_effect = [MagicMock(all=MagicMock(return_value=rows)) for rows in results]

    @asynccontextmanager
    async def factory():
        yield session

    return factory, session


@pytest.mark.asyncio
async def test_keyset_rotates_through_shared_and_private_even_if_prefix_never_archives(
    monkeypatch, caplog
):
    wid = uuid4()
    agent, other = UUID(int=1), UUID(int=2)
    user = uuid4()
    shared = (agent, None)
    private = (agent, user)
    last = (other, None)
    factory, session = pages([shared, private], [private, last], [last], [shared, private])
    redis = Cursor()
    govern = AsyncMock(side_effect=[0, RuntimeError("sensitive content"), 1, 0])
    monkeypatch.setattr(job, "_govern_owner", govern)
    for expected in (0, 0, 1, 0):
        assert await job.govern_page(factory, redis, wid, limit=1) == expected
    assert govern.await_args_list == [
        call(factory, wid, *pair) for pair in (shared, private, last, shared)
    ]
    assert "sensitive content" not in caplog.text
    queries = [sql(c.args[0]) for c in session.execute.await_args_list]
    for statement in queries:
        assert "SELECT DISTINCT" in statement and "NULLS FIRST" in statement
        assert f"workspace_id = '{wid}'" in statement and "status = 'ACTIVE'" in statement
        assert "LIMIT 2" in statement and "OFFSET" not in statement
        assert "content" not in statement
    assert "owner_user_id IS NOT NULL" in queries[1]
    assert f"agent_id > '{agent}'" in queries[2]
    assert f"owner_user_id > '{user}'" in queries[2]
    assert queries[0] == queries[3]


@pytest.mark.asyncio
async def test_competing_worker_loses_claim_and_cancellation_propagates(monkeypatch):
    wid = uuid4()
    factory, _ = pages([(uuid4(), None)], [(uuid4(), None)])
    redis = AsyncMock()
    redis.get.return_value = None
    redis.eval.side_effect = [0, 1]
    govern = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(job, "_govern_owner", govern)
    assert await job.govern_page(factory, redis, wid, limit=1) == 0
    govern.assert_not_awaited()
    with pytest.raises(asyncio.CancelledError):
        await job.govern_page(factory, redis, wid, limit=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, UUID(int=7)])
async def test_real_store_soft_archival_no_extraction_or_policy_override(owner):
    wid, agent = uuid4(), uuid4()
    now = datetime.now(UTC)

    def memory(age, salience):
        return SimpleNamespace(
            id=uuid4(),
            content="sample",
            created_at=now - timedelta(days=age),
            last_used_at=None,
            status=ACTIVE,
            salience=salience,
            provenance={"source": "original"},
        )

    old = memory(200, 1)
    valuable = memory(200, 4)
    recent = memory(240, 1)
    recent.last_used_at = now
    factory, session = pages([(agent, owner)], [])
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[old, valuable, recent]))
    assert await job.govern_page(factory, Cursor(), wid, limit=2) == 1
    assert old.status == SUPERSEDED and old.superseded_by_id is None
    assert old.provenance["source"] == "original"
    assert old.provenance["archived_reason"] == "stale_low_value"
    assert old.provenance["archived_at"]
    assert recent.status == valuable.status == ACTIVE
    # A single locked read now provides the entire set for ranking.
    session.scalars.assert_awaited_once()
    lock = sql(session.scalars.await_args.args[0])
    assert "FOR UPDATE NOWAIT" in lock
    assert "ORDER BY workspace_memories.id" in lock and "SKIP LOCKED" not in lock
    assert f"workspace_id = '{wid}'" in lock and f"agent_id = '{agent}'" in lock
    assert "status = 'ACTIVE'" in lock
    assert ("owner_user_id IS NULL" if owner is None else f"owner_user_id = '{owner}'") in lock
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_cursor_is_per_workspace_and_empty_tail_restarts_scan(monkeypatch):
    a, b, agent, user = uuid4(), uuid4(), uuid4(), uuid4()
    redis = Cursor()
    start = (agent, None)
    factory, session = pages([start, (agent, user)], [start], [], [start])
    govern = AsyncMock(return_value=0)
    monkeypatch.setattr(job, "_govern_owner", govern)
    for workspace in (a, b, a, a):
        await job.govern_page(factory, redis, workspace, limit=1)
    queries = [sql(c.args[0]) for c in session.execute.await_args_list]
    assert "owner_user_id IS NOT NULL" not in queries[1]
    assert "owner_user_id IS NOT NULL" in queries[2]
    assert queries[3] == queries[0]
    assert govern.await_args_list == [call(factory, w, agent, None) for w in (a, b, a)]
    assert not redis.positions


@pytest.mark.asyncio
async def test_busy_owner_never_governs_a_partial_set_and_next_owner_runs():
    wid, agent, user = uuid4(), uuid4(), uuid4()
    session = AsyncMock()
    page = MagicMock()
    page.all.return_value = [(agent, None), (agent, user)]
    session.execute.return_value = page
    session.scalars.side_effect = [TimeoutError(), MagicMock(all=MagicMock(return_value=[]))]

    @asynccontextmanager
    async def factory():
        yield session

    assert await job.govern_page(factory, Cursor(), wid, limit=2) == 0
    assert session.scalars.await_count == 2
    assert "owner_user_id IS NULL" in sql(session.scalars.await_args_list[0].args[0])
    assert f"owner_user_id = '{user}'" in sql(session.scalars.await_args.args[0])
    session.commit.assert_awaited_once()
