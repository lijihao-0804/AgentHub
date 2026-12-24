"""Deliver composed UI through the published Coach API with colliding client keys."""

import json
from uuid import uuid4

import pytest

from tests.integration.test_coach_chat import _events
from tests.integration.test_coach_code import _absent, _open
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


def _example(label, cost):
    graph = {
        "type": "graph",
        "title": label + "路线",
        "nodes": ["起点", "中转", "终点"],
        "edges": [[0, 2, 9], [0, 1, cost], [1, 2, 2]],
        "start": 0,
    }
    total = cost + 2
    blocks = [
        {
            "type": "table",
            "title": label + "费用",
            "columns": ["方案", "总价"],
            "rows": [["直达", 9], ["换乘", total]],
        },
        graph,
        {
            "type": "bars",
            "title": label + "比较",
            "labels": ["直达", "换乘"],
            "values": [9, total],
        },
        {"type": "sequence", "title": label + "顺序", "items": graph["nodes"], "active": 1},
    ]
    raw = json.dumps({"v": 1, "blocks": blocks}, ensure_ascii=False)
    answer = f"经中转到终点的费用为 {total}，比直达少 {9 - total}。"
    chunks = ("[[u", "i:" + raw, "]", "]\n", answer[:5], answer[5:])
    # Independent expected GET projection. No derived frames in the model header.
    graph["steps"] = [
        {"node": 0, "distances": [0, cost, 9], "parents": [None, 0, 0]},
        {"node": 1, "distances": [0, cost, total], "parents": [None, 0, 1]},
        {"node": 2, "distances": [0, cost, total], "parents": [None, 0, 1]},
    ]
    return chunks, answer, {"v": 1, "blocks": blocks}


async def _denied(client, headers, path, run, body, private):
    target = f"{path}/runs/{run}"
    key = {"client_token": body["client_token"]}
    for response in (
        await client.get(target, headers=headers),
        await client.get(target + "/stream?after_sequence=0", headers=headers),
        await client.post(path + "/turns/resolve", headers=headers, json=key),
        await client.post(path + "/turns/stream", headers=headers, json=body),
    ):
        assert response.status_code == 404, response.text
        assert "x-agenthub-run-id" not in response.headers
        assert "x-agenthub-turn-id" not in response.headers
        _absent(private, response.text)


async def test_same_key_compositions_survive_independent_replay_and_revoke(db_factory, monkeypatch):
    client, alice, model = await classroom(db_factory, monkeypatch)
    bob = {**alice, "X-Coach-Subject": str(uuid4())}
    key = {"client_token": uuid4().hex}
    body = {
        **key,
        "input_text": "自拟一个最短路例子，用表格、有向图、柱状图和步骤序列说明换乘费用。",
        "presentation": "interactive-v1",
    }
    examples = [_example("东线", 0), _example("西线", 4)]
    _script(monkeypatch, model, *(chunks for chunks, _, _ in examples))
    hidden = ("[[ui:", "interactive_view", "coach_view", "东线", "西线")
    receipts = []
    async with client:
        for headers, (_, answer, view) in zip((alice, bob), examples, strict=True):
            path, thread = await _open(client, headers)
            run, turn, live = await _post(client, path, headers, body)
            _check_text(live, answer, live=True)
            _absent(hidden, live)
            response = await client.get(f"{path}/runs/{run}", headers=headers)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["id"] == str(run) and result["thread_id"] == str(thread)
            assert result["status"] == "SUCCEEDED" and result["final_output"] == answer
            assert result["interactive_view"] == view
            receipts.append((path, thread, run, turn, live, result))

        for index, other in enumerate((bob, alice)):
            path, thread, run, turn, _, result = receipts[index]
            other_path, other_thread, other_run, other_turn, _, _ = receipts[1 - index]
            assert thread != other_thread and run != other_run and turn != other_turn
            private = (*hidden, str(run), str(turn), result["final_output"])
            await _denied(client, other, path, run, body, private)
            # A valid binding must not authorize an unrelated run by ID.
            mixed = await client.get(f"{other_path}/runs/{run}", headers=other)
            assert mixed.status_code == 404, mixed.text
            _absent(private, mixed.text)

        for headers, (path, thread, run, turn, live, result) in zip(
            (alice, bob), receipts, strict=True
        ):
            private = (*hidden, str(run), str(turn), result["final_output"])
            resolved = await client.post(path + "/turns/resolve", headers=headers, json=key)
            assert resolved.status_code == 200, resolved.text
            assert resolved.json() == {
                "thread_id": str(thread),
                "run_id": str(run),
                "turn_id": str(turn),
            }
            same_run, same_turn, replay = await _post(client, path, headers, body)
            assert (same_run, same_turn) == (run, turn)
            cursor = live[0]["sequence"]
            target = f"{path}/runs/{run}"
            tail = _events(
                await client.get(f"{target}/stream?after_sequence={cursor}", headers=headers), run
            )
            assert tail[0]["sequence"] > cursor
            for events in (replay, tail):
                _check_text(events, result["final_output"], live=False)
                _absent(hidden, events)
                assert events[-1]["event_id"] == live[-1]["event_id"]
            assert (await client.get(target, headers=headers)).json() == result
            # Bob must still recover his own receipt after Alice's deletion.
            assert (await client.delete(path, headers=headers)).status_code == 204
            await _denied(client, headers, path, run, body, private)
        assert len(model.requests) == 2
