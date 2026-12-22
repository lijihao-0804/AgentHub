"""Coach selection ownership and durable request identity on isolated SQLite."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from apps.api import coach_turns
from apps.api.coach_input import CoachTurn
from apps.api.routes import coach
from packages.agent_runtime.models import AgentRun
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest, reserve_request
from tests.unit.test_coach_presentation_read import site, store

__all__ = ["site", "store"]
pytestmark = pytest.mark.asyncio

_TABLE = {"type": "table", "title": "数据", "columns": ["列"], "rows": [["D7Only"], ["OtherRow"]]}
_ANIMATION = {"type": "animation", "problem_id": 146}


def _source(site, *blocks):
    site.step(1, safe_metadata={"tool_count": 0}, coach_view={"v": 1, "blocks": list(blocks)})


def _post(site, token, *, access=None, conversation=None, **selection):
    conversation = conversation or site.store.rows[CoachBinding]["conversation_id"]
    request = Request(
        {"type": "http", "app": site.app, "path_params": {"conversation_id": str(conversation)}}
    )
    site.app.state.db_session_factory.begin = site.store.factory.begin
    payload = CoachTurn.model_validate(
        {
            "input_text": "这里为什么这样？",
            "presentation": "interactive-v1",
            "client_token": token,
            "view_event": {"run_id": str(site.store.run), "block": 0, "frame": 0, **selection},
        }
    )
    return coach.stream_turn(conversation, payload, request, access or site.access)


def _receipts(site, token):
    with site.store.engine.connect() as db:
        return db.scalars(
            select(CoachRequest.digest).where(CoachRequest.client_token == token)
        ).all()


@pytest.mark.parametrize("fault", ["subject", "thread", "reservation", "revoked", "unknown"])
async def test_foreign_or_stale_source_never_reserves_or_submits(site, monkeypatch, fault):
    _source(site, _TABLE)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    token = uuid4().hex
    options = {}
    with site.store.engine.begin() as db:
        binding = site.store.tables[CoachBinding]
        if fault == "subject":
            options["access"] = replace(site.access, subject_id=uuid4())
        elif fault == "thread":
            # A second live binding for the same actor, agent and subject.
            options["conversation"] = uuid4()
            db.execute(
                binding.insert(),
                site.store.rows[CoachBinding]
                | {"conversation_id": options["conversation"], "thread_id": uuid4()},
            )
        elif fault == "reservation":
            db.execute(site.store.tables[CoachRequest].delete())
        elif fault == "revoked":
            db.execute(binding.update().values(revoked_at=datetime.now(UTC)))
        else:
            options["run_id"] = str(uuid4())
    with pytest.raises(AgentHubError) as exc:
        await _post(site, token, **options)
    assert exc.value.status_code == 404
    assert "D7Only" not in str(exc.value)
    assert not _receipts(site, token)
    submit.assert_not_awaited()


@pytest.mark.parametrize("fault", ["blank", "failed", "tools", "legacy", "superseded", "frame"])
async def test_only_an_item_in_the_formal_get_can_be_selected(site, monkeypatch, fault):
    _source(site, _TABLE)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    if fault in ("legacy", "superseded"):
        site.step(
            2,
            choice="tree" if fault == "legacy" else None,
            coach_view={"v": 1, "blocks": [_TABLE]} if fault == "legacy" else None,
        )
    elif fault != "frame":
        updates = {
            "blank": {"final_output": " "},
            "failed": {"status": "FAILED"},
            "tools": {"tool_call_count": 1},
        }
        with site.store.engine.begin() as db:
            db.execute(site.store.tables[AgentRun].update().values(**updates[fault]))
    token = uuid4().hex
    with pytest.raises(AgentHubError) as exc:
        await _post(site, token, frame=2 if fault == "frame" else 0)
    assert exc.value.status_code == 422
    assert not _receipts(site, token)
    submit.assert_not_awaited()


@pytest.mark.parametrize(
    ("original", "changed"),
    [
        ({}, {"block": 1}),
        ({}, {"frame": 1}),
        ({"block": 2, "cue": "访问甲"}, {"block": 2, "cue": "访问乙"}),
    ],
)
async def test_valid_change_conflicts_even_if_two_blocks_are_identical(
    site, monkeypatch, original, changed
):
    _source(site, _TABLE, _TABLE, _ANIMATION)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    token = uuid4().hex
    await _post(site, token, **original)
    first = _receipts(site, token)
    assert len(first) == 1
    material = submit.await_args.kwargs["material_text"]
    assert "OtherRow" not in material and str(site.store.run) not in material
    await _post(site, token, **original)
    with pytest.raises(AgentHubError) as exc:
        await _post(site, token, **changed)
    assert exc.value.status_code == 409
    assert submit.await_count == 2
    assert _receipts(site, token) == first


@pytest.mark.parametrize("change", [{"input": [1, 4]}, {"target": 3}])
async def test_sample_key_order_is_stable_but_data_is_bound(site, monkeypatch, change):
    sample = {"type": "example", "kind": "binary_search", "input": [1, 3], "target": 1}
    _source(site, sample)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    token = uuid4().hex
    await _post(site, token, sample=sample)
    await _post(site, token, sample=dict(reversed(sample.items())))
    with pytest.raises(AgentHubError) as exc:
        await _post(site, token, sample=sample | change)
    assert exc.value.status_code == 409
    assert submit.await_count == 2
    assert len(_receipts(site, token)) == 1


async def test_existing_token_does_not_bypass_source_revocation(site, monkeypatch):
    _source(site, _TABLE)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    token = uuid4().hex
    await _post(site, token)
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
    for frame in (0, 1):
        with pytest.raises(AgentHubError) as exc:
            await _post(site, token, frame=frame)
        assert exc.value.status_code == 404
    submit.assert_awaited_once()


async def test_revoke_after_source_read_blocks_turn_creation(site, monkeypatch):
    _source(site, _TABLE)
    read = coach.selection_material

    async def revoke_after_read(*args, **kwargs):
        material = await read(*args, **kwargs)
        assert "D7Only" in material
        with site.store.engine.begin() as db:
            db.execute(
                site.store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC))
            )
        return material

    monkeypatch.setattr(coach, "selection_material", revoke_after_read)
    runtime = SimpleNamespace(session_factory=site.app.state.db_session_factory)
    monkeypatch.setattr(coach_turns, "get_coach_runtime", lambda _: runtime)
    threads = Mock()
    monkeypatch.setattr(coach_turns, "coach_threads", threads)
    token = uuid4().hex
    with pytest.raises(AgentHubError) as exc:
        await _post(site, token)
    assert exc.value.status_code == 404
    threads.assert_not_called()
    assert not _receipts(site, token)


@pytest.mark.parametrize("fault", ["revoked", "deleted", "workspace"])
@pytest.mark.parametrize("token_kind", ["fresh", "same", "changed"])
async def test_reservation_rechecks_binding_before_accepting_or_comparing_digest(
    store, fault, token_kind
):
    binding = store.tables[CoachBinding]
    with store.engine.begin() as db:
        if fault == "deleted":
            db.execute(binding.delete())
        elif fault == "workspace":
            db.execute(binding.update().values(workspace_id=uuid4()))
        else:
            db.execute(binding.update().values(revoked_at=datetime.now(UTC)))
    with pytest.raises(AgentHubError) as exc:
        await reserve_request(
            store.factory,
            store.context,
            thread_id=store.keys["thread_id"],
            client_token=uuid4().hex if token_kind == "fresh" else store.token,
            digest=("c" if token_kind == "changed" else "b") * 64,
        )
    assert exc.value.status_code == 404
    with store.engine.connect() as db:
        assert db.execute(select(CoachRequest.client_token, CoachRequest.digest)).all() == [
            (store.token, "b" * 64)
        ]


async def test_postgres_insert_and_replay_lock_the_live_binding_in_one_transaction(store):
    factory = MagicMock()
    session = factory.begin.return_value.__aenter__.return_value
    session.scalar = AsyncMock(side_effect=[None, "b" * 64])
    session.execute = AsyncMock(return_value=Mock())
    session.execute.return_value.scalar_one_or_none.return_value = store.keys["thread_id"]
    await reserve_request(
        factory,
        store.context,
        thread_id=store.keys["thread_id"],
        client_token=store.token,
        digest="b" * 64,
    )
    factory.begin.assert_called_once()
    insert = session.scalar.await_args_list[0].args[0]
    replay = session.execute.await_args.args[0]
    for statement in (insert, replay):
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "FROM coach_bindings" in sql and "FOR SHARE" in sql
        assert "coach_bindings.revoked_at IS NULL" in sql
        assert "coach_bindings.workspace_id =" in sql and "coach_bindings.thread_id =" in sql
