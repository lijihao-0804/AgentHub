"""Graph frames are computed on Coach GET. Trace frames come from the model."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import RunStep
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_presentation import _check_step, _check_text, _post, _script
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

_GRAPH = {
    "type": "graph",
    "title": "D3有向图",
    "nodes": ["甲", "乙", "丙", "源", "孤"],
    "edges": [
        [3, 2, 1],
        [3, 1, 1],
        [3, 0, 7],
        [2, 1, 0],
        [1, 2, 0],
        [1, 0, 2],
        [2, 0, 2],
        [4, 3, 1],
    ],
    "start": 3,
}
# Hand-computed after each relaxation. Node 1 wins the tie despite edge order.
# The zero-weight cycle must not reparent either endpoint. Node 4 only points in.
_STEPS = [
    {"node": 3, "distances": [7, 1, 1, 0, None], "parents": [3, 3, 3, None, None]},
    {"node": 1, "distances": [3, 1, 1, 0, None], "parents": [1, 3, 3, None, None]},
    {"node": 2, "distances": [3, 1, 1, 0, None], "parents": [1, 3, 3, None, None]},
    {"node": 0, "distances": [3, 1, 1, 0, None], "parents": [1, 3, 3, None, None]},
]
_TRACE = {
    "type": "trace",
    "title": "D3辗转相除",
    "frames": [
        {"caption": "先求余数", "cells": [48, 18, "余", 12], "active": 3},
        {"caption": "用除数和余数继续", "cells": [18, 12, 6], "active": 2},
        {"caption": "整除后停止", "cells": [12, 6, 0], "active": 2},
        {"caption": "最大公因数", "cells": [6], "active": 0},
    ],
}
_AUX = {"type": "sequence", "title": "D3阶段", "items": ["初始化", "迭代"], "active": 0}
_PRIVATE = ("[[ui:", "interactive_view", "coach_view", "D3有向图", "D3辗转相除", "D3阶段")


async def _round_trip(factory, monkeypatch, blocks, expected):
    graph = blocks[1]["type"] == "graph"
    question = (
        "请用带零权环和不可达点的有向图逐步演示 Dijkstra。"
        if graph
        else "请逐步演示辗转相除法求 48 和 18 的最大公因数。"
    )
    answer = (
        "每次选距离最小的未定型节点，再尝试松弛它的出边。"
        if graph
        else "依次得到余数 12、6、0，最后一个非零余数 6 是最大公因数。"
    )
    view = {"v": 1, "blocks": blocks}
    raw = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    client, owner, model = await classroom(factory, monkeypatch)
    _script(monkeypatch, model, ("[[u", "i:" + raw[:30], raw[30:] + "]", "]\n", answer))
    body = {"input_text": question, "client_token": uuid4().hex, "presentation": "interactive-v1"}
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, body)
        _check_text(live, answer, live=True)
        _absent(_PRIVATE, live)
        target = f"{path}/runs/{run}"

        async def status():
            response = await client.get(target, headers=owner)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["status"] == "SUCCEEDED" and result["final_output"] == answer
            if expected is None:
                _absent(_PRIVATE, result)
            else:
                assert result["interactive_view"] == {"v": 1, "blocks": [_AUX, expected]}
            return result

        first = await status()
        again, same_turn, replay = await _post(client, path, owner, body)
        assert (again, same_turn) == (run, turn)
        _check_text(replay, answer, live=False)
        _absent(_PRIVATE, replay)
        assert await status() == first
        assert len(model.requests) == 1

    await _check_step(factory, run, None)
    await _check_storage(factory, thread, {run: (turn, question)}, ("[[ui:", "interactive_view"))
    # A fresh session after both GETs also detects accidental write-back of derived frames.
    async with factory() as session:
        rows = await session.execute(
            select(
                RunStep.kind,
                RunStep.safe_metadata,
                RunStep.coach_view,
                RunStep.coach_view.is_(None),
            ).where(RunStep.agent_run_id == run)
        )
        for kind, metadata, stored, sql_null in rows:
            _absent(_PRIVATE, metadata)
            original = view if expected is not None and kind == "MODEL" else None
            assert stored == original
            assert sql_null is (original is None)


async def test_graph_get_recomputes_steps_without_persisting_them(db_factory, monkeypatch):
    await _round_trip(db_factory, monkeypatch, [_AUX, _GRAPH], {**_GRAPH, "steps": _STEPS})


async def test_variable_width_algorithm_trace_round_trip(db_factory, monkeypatch):
    await _round_trip(db_factory, monkeypatch, [_AUX, _TRACE], _TRACE)


@pytest.mark.parametrize(
    "blocks",
    [
        [_AUX, {**_GRAPH, "steps": _STEPS}],
        [_AUX, {**_GRAPH, "edges": [[0, 1, 0], [0, 1, 1]]}],
        [
            _AUX,
            {**_TRACE, "frames": [*_TRACE["frames"][:-1], {**_TRACE["frames"][-1], "active": 1}]},
        ],
        [_AUX, _GRAPH, _TRACE],
    ],
    ids=["model-supplied-steps", "duplicate-edge", "short-frame-index", "graph-and-trace"],
)
async def test_invalid_dynamic_block_leaves_only_text(db_factory, monkeypatch, blocks):
    await _round_trip(db_factory, monkeypatch, blocks, None)
