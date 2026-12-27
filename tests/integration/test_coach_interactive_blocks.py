"""Composed Coach views survive JSONB only on the successful private MODEL step."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.threads.models import ThreadTurn
from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_interactive import (
    _ANSWER,
    _body,
    _management_reads,
    _storage,
    _visible,
)
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_TABLE = {
    "type": "table",
    "title": "表D3甲 · 写入与读取",
    "columns": ["键", "变化量"],
    "rows": [['键"甲" & 乙', -999999], ["路径\\丙 | δ", 999999], ["零", 0]],
}
_BARS = {
    "type": "bars",
    "title": "柱D3乙",
    "labels": ["甲", "乙", "丙"],
    "values": [-2, 0, 5],
}
_SEQUENCE = {
    "type": "sequence",
    "title": "序D3丙",
    "items": ["写入①", "命中②", "淘汰③"],
    "active": 0,
}
_ANIMATION = {"type": "animation", "problem_id": 146}
_EXAMPLE = {"type": "example", "kind": "lru_cache"}
_MARKERS = (_TABLE["title"], _BARS["title"], _SEQUENCE["title"], "丙 | δ", "写入①")


def _chunks(view):
    # Split within the JSON string escape as well as the closing control marker.
    text = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    cut = text.index("\\") + 1
    return ("[[u", "i:" + text[:cut], text[cut:] + "]", "]", "\n", _ANSWER)


async def _ordinary_storage(factory, run):
    async with factory() as session:
        for model, key in (
            (ThreadTurn, ThreadTurn.agent_run_id),
            (AgentRun, AgentRun.id),
            (AgentRunEvent, AgentRunEvent.agent_run_id),
            (RunStep, RunStep.agent_run_id),
        ):
            columns = [c for c in model.__table__.columns if c.name != "coach_view"]
            rows = (await session.execute(select(*columns).where(key == run))).all()
            assert rows
            _absent(_MARKERS, rows)


@pytest.mark.parametrize(
    "blocks",
    [
        [_SEQUENCE, _ANIMATION, _TABLE, _BARS],
        [_TABLE, {**_BARS, "values": [-9, -2, -1]}, _EXAMPLE, _SEQUENCE],
    ],
    ids=["animation-zero", "example-all-negative"],
)
async def test_composition_order_private_history_and_replay(db_factory, monkeypatch, blocks):
    client, owner, model = await classroom(db_factory, monkeypatch)
    view = {"v": 1, "blocks": blocks}
    follow_answer = "因为读操作也会更新最近使用顺序。"
    _script(monkeypatch, model, _chunks(view), (follow_answer,))
    body = _body()
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, body)
        _visible(live, live=True)
        _absent(_MARKERS, live)
        target = f"{path}/runs/{run}"
        status = await client.get(target, headers=owner)
        assert status.status_code == 200, status.text
        result = status.json()
        assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
        assert result["interactive_view"] == view
        assert result["presentation_status"] == "delivered"
        _absent(("coach_view", "[[ui:", "teaching_view"), result)
        workspace = await _storage(db_factory, thread, run, turn, view)
        await _ordinary_storage(db_factory, run)
        await _management_reads(
            db_factory,
            workspace,
            run,
            client=client,
            conversation=path,
            owner=owner,
            markers=_MARKERS,
        )

        again, same_turn, replay = await _post(client, path, owner, body)
        assert (again, same_turn) == (run, turn)
        _visible(replay, live=False)
        _absent(_MARKERS, replay)
        follow = {"input_text": "为什么读操作也有影响？", "client_token": uuid4().hex}
        next_run, _, events = await _post(client, path, owner, follow)
        _check_text(events, follow_answer, live=True)
        assert next_run != run and len(model.requests) == 2
        messages = model.requests[-1].messages
        assert [m.content for m in messages if m.role == "assistant"] == [_ANSWER]
        _absent((*_MARKERS, "[[ui:", "interactive_view", "coach_view"), messages)
        await _ordinary_storage(db_factory, next_run)
        assert (await client.get(target, headers=owner)).json() == result

        # Revalidate the complete persisted view, even if only its last block is corrupt.
        corrupt = {"v": 1, "blocks": [*blocks[:-1], {**blocks[-1], "extra": True}]}
        async with db_factory.begin() as session:
            await session.execute(
                update(RunStep)
                .where(RunStep.agent_run_id == run, RunStep.kind == "MODEL")
                .values(coach_view=corrupt)
            )
        damaged = await client.get(target, headers=owner)
        assert damaged.status_code == 200
        expected = {k: v for k, v in result.items() if k != "interactive_view"}
        # The stored receipt can't claim delivery once projection fails.
        expected["presentation_status"] = "invalid"
        assert damaged.json() == expected
        _absent((*_MARKERS, "interactive_view", "coach_view", "[[ui:"), damaged.text)


@pytest.mark.parametrize(
    "last",
    [{**_SEQUENCE, "active": 3}, _EXAMPLE],
    ids=["out-of-range-active", "two-special-blocks"],
)
async def test_invalid_last_block_discards_whole_composition(db_factory, monkeypatch, last):
    client, owner, model = await classroom(db_factory, monkeypatch)
    view = {"v": 1, "blocks": [_TABLE, _ANIMATION, _BARS, last]}
    _script(monkeypatch, model, _chunks(view))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, _body())
        _visible(live, live=True)
        _absent(_MARKERS, live)
        status = await client.get(f"{path}/runs/{run}", headers=owner)
        assert status.status_code == 200, status.text
        result = status.json()
        assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
        _absent((*_MARKERS, "interactive_view", "coach_view", "[[ui:"), result)
        await _storage(db_factory, thread, run, turn, None)
        await _ordinary_storage(db_factory, run)
