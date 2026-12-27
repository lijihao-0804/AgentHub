"""Synthetic read authorization, signed project observations and per-run isolation."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api import coach_grant
from apps.api.coach_auth import CoachAccess
from apps.api.coach_input import CoachTurn
from apps.api.coach_keys import LEARNING
from apps.api.routes import coach
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
    prepare_material,
    restore_material,
)
from packages.core import project_binding
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)
from packages.knowledge import authorized_chains
from packages.model_gateway.contracts import ModelMessage
from packages.threads.coach_binding import CoachBindings
from tests.unit.test_authorized_chains import batch as batch
from tests.unit.test_authorized_chains import select
from tests.unit.test_coach_grant import KEY, NOW, _signed
from tests.unit.test_coach_v1_identity import identity as identity
from tests.unit.test_coach_v1_identity import store as store


@pytest.mark.parametrize("adaptive", [False, True])
@pytest.mark.parametrize("column", ["text", "locator"])
def test_final_read_loaded_columns_must_agree(batch, adaptive, column):
    pool, items = batch
    bridge, anchor = items
    live = pool.current[bridge.chunk_id][0]
    live.text, live.locator = bridge.text, dict(bridge.locator)
    assert select(pool, items, adaptive=adaptive)[0] is anchor
    setattr(live, column, "Revised body" if column == "text" else {"page": 77})
    # A budget that would omit the bridge cannot excuse a conflicting final read.
    with pytest.raises(PermissionError):
        select(pool, items, adaptive=adaptive, max_hops=1)


@pytest.mark.parametrize("adaptive", [False, True])
def test_replaced_final_key_with_unchanged_count_never_reaches_ranker(batch, adaptive, monkeypatch):
    pool, items = batch
    bridge, anchor = items
    pool.current[uuid4().hex] = pool.current.pop(bridge.chunk_id)
    monkeypatch.setattr(authorized_chains, "_Local", lambda _: pytest.fail("premature index"))
    with pytest.raises(PermissionError):
        select(pool, (anchor, bridge), adaptive=adaptive)


@pytest.mark.parametrize("adaptive", [False, True])
def test_withdrawn_identical_copy_cannot_shadow_survivor(batch, adaptive):
    pool, (old, keep) = batch
    chunk, doc, _ = pool.hydrated[old.chunk_id]
    chunk.text, doc.name = keep.text, keep.metadata["document_name"]
    del pool.current[old.chunk_id]
    result = select(pool, (keep,), adaptive=adaptive)
    assert len(result) == 1 and result[0] is keep
    with pytest.raises(PermissionError):
        select(pool, (replace(keep, source=old.source),), adaptive=adaptive)


def _facts(target):
    raw = (
        f"【S7】团队：制图管线：目标出图量为{target}份，耗时为4秒。"
        "【S9】团队：制图管线耗时为4000毫秒。"
        "【S2】团队：制图管线出图量为17份。"
    )
    return {"project": {"material": raw}}


@pytest.fixture
def scope(monkeypatch):
    # Replace the verifier's environment wholesale with a synthetic mapping.
    monkeypatch.setattr(coach_grant, "os", SimpleNamespace(environ={LEARNING: KEY}))
    monkeypatch.setattr(coach_grant, "time", SimpleNamespace(time=lambda: NOW))
    return dict(subject_id=uuid4(), conversation_id=uuid4(), client_token=uuid4().hex)


def _turn(scope, target):
    grant = _signed(scope, facts=_facts(target))
    verified = coach_grant.verify_learning(grant, **scope, problem_id=None)
    source = interview_evidence(parse_material(verified["project"]["material"]), strategy="bound")
    assert source.bound
    return TurnMaterial(
        uuid4(), selection_data(source), selection_task(source), project_source=source
    )


def test_hidden_target_change_requires_own_grant_even_when_positions_match(scope):
    original = _signed(scope, facts=_facts(17))
    other = _signed(scope, facts=_facts(19))
    swapped = original.model_copy(update={"facts": other.facts})
    with pytest.raises(AgentHubError) as denied:
        coach_grant.verify_learning(swapped, **scope, problem_id=None)
    assert denied.value.status_code == 403
    assert "制图管线" not in str(denied.value)
    for grant, target in ((original, 17), (other, 19)):
        assert coach_grant.verify_learning(grant, **scope, problem_id=None) == _facts(target)


@pytest.mark.asyncio
async def test_concurrent_identical_projection_keeps_distinct_targets_and_positions(scope):
    left = _turn(scope, 17)
    right = _turn(scope | {"client_token": uuid4().hex}, 19)
    assert (left.text, left.model_task) == (right.text, right.model_task)
    with pytest.raises(AgentHubError):
        replace(left, project_source=right.project_source)
    user = ModelMessage("user", PROJECT_REQUEST)

    async def consume(turn, other, expected):
        with bind_turn_material(turn):
            await asyncio.sleep(0)
            active = current_turn_material()
            assert active.run_id == turn.run_id
            source = active.project_source
            brief = source.measurements
            assert [
                brief.notes[p.note][p.start : p.end] for p in project_binding.positions(brief)
            ] == ["4000毫秒", "17份"]
            assert project_binding.resolve(brief, "2,1") == (expected, "Y")
            assert project_binding.resolve(brief, "1,2") is None
            assert cited_probe(source, "2,1").startswith("【S7】【S9】【S2】")
            messages = prepare_material([user], active, run_id=turn.run_id)
            with pytest.raises(AgentHubError):
                restore_material(messages, user, other)
            assert restore_material(messages, user, active) == (user,)
        assert current_turn_material() is None

    await asyncio.gather(consume(left, right, "Y"), consume(right, left, "N"))
    assert current_turn_material() is None


@pytest.mark.asyncio
async def test_revocation_is_per_conversation_even_with_same_project_and_token(
    scope, identity, store, monkeypatch
):
    factory, _ = store
    context, first = identity
    sibling = first | {"conversation_id": uuid4()}
    access = CoachAccess(context, first["subject_id"], first["agent_id"])
    bindings = CoachBindings(factory)
    retired = await bindings.reserve(context, **first)
    active = await bindings.reserve(context, **sibling)
    assert retired != active
    monkeypatch.setattr(coach, "get_db_session_factory", lambda _: factory)
    reserve, submit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)

    async def send(destination, signed_for):
        grant = _signed(scope | signed_for, facts=_facts(17))
        turn = CoachTurn(
            input_text=PROJECT_REQUEST, client_token=scope["client_token"], learning_context=grant
        )
        await coach.stream_turn(destination["conversation_id"], turn, Mock(), access)

    await bindings.revoke(context, **first)
    for destination, authorized, status in ((first, first, 404), (sibling, first, 403)):
        with pytest.raises(AgentHubError) as denied:
            await send(destination, authorized)
        assert denied.value.status_code == status
    reserve.assert_not_awaited()
    submit.assert_not_awaited()
    await send(sibling, sibling)
    reserve.assert_awaited_once()
    assert reserve.await_args.kwargs["thread_id"] == active
    submit.assert_awaited_once()
