"""Coach proposes a typed command. Only the site can confirm or execute it."""

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import AgentThread, ThreadTurn
from tests.integration.test_coach_code import _open, _submit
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

PIN = "把第146题加入明日学习计划"
SYNC = "同步LeetCode"
FULL = "完整同步LeetCode"
COMMANDS = {
    PIN: ("pin_problem_for_tomorrow", {"problem_id": 146}),
    "把第1题加入明日学习计划": ("pin_problem_for_tomorrow", {"problem_id": 1}),
    "将第100000000题标记为薄弱": ("mark_problem", {"problem_id": 100000000, "mark": "weak"}),
    "将第146题标记为薄弱": ("mark_problem", {"problem_id": 146, "mark": "weak"}),
    "将第146题标记为已掌握": ("mark_problem", {"problem_id": 146, "mark": "mastered"}),
    "将第146题标记为复习中": ("mark_problem", {"problem_id": 146, "mark": "reviewing"}),
    "将第146题标记为清除标记": ("mark_problem", {"problem_id": 146, "mark": "clear"}),
    "清除第146题的标记": ("mark_problem", {"problem_id": 146, "mark": "clear"}),
    "清除第146题标记": ("mark_problem", {"problem_id": 146, "mark": "clear"}),
    "把每日学习目标设置为1轮": ("set_daily_goal", {"rounds": 1}),
    "把每日学习目标设置为3轮": ("set_daily_goal", {"rounds": 3}),
    "把每日学习目标设置为50轮": ("set_daily_goal", {"rounds": 50}),
    SYNC: ("sync_leetcode", {"full": False}),
    FULL: ("sync_leetcode", {"full": True}),
}


def _body(command):
    return {"input_text": command, "client_token": uuid4().hex}


def _proposal(response, thread, command):
    assert response.status_code == 200, response.text
    data = response.json()
    proposal_id = UUID(data["proposal_id"])
    assert proposal_id.int and proposal_id != thread
    tool, args = COMMANDS[command]
    assert data == {
        "thread_id": str(thread),
        "proposal_id": str(proposal_id),
        "tool_name": tool,
        "arguments": args,
    }
    # JSON true and 1 compare equal in Python but have different tool contracts.
    for key, value in args.items():
        assert type(data["arguments"][key]) is type(value)
    return proposal_id


async def _check_activity(factory, model, thread, *, chats=()):
    # Each classroom seeds a new workspace. Also catch orphan Runs without thread_id.
    async with factory() as session:
        workspace = await session.scalar(
            select(AgentThread.workspace_id).where(AgentThread.id == thread)
        )
        assert workspace is not None
        for table, expected in (
            (AgentRun, [r for r, _ in chats]),
            (ThreadTurn, [t for _, t in chats]),
        ):
            ids = await session.scalars(select(table.id).where(table.workspace_id == workspace))
            assert set(ids) == set(expected)
    assert len(model.requests) == len(chats)


async def test_exact_commands_only_propose(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        ids = set()
        for command in COMMANDS:
            body = _body(command)
            response = await client.post(path + "/proposals", headers=headers, json=body)
            ids.add(_proposal(response, thread, command))
        assert len(ids) == len(COMMANDS)
        await _check_activity(db_factory, model, thread)


async def test_subject_authentication_isolation_and_revocation(db_factory, monkeypatch):
    client, alice, model = await classroom(db_factory, monkeypatch)
    bob = {**alice, "X-Coach-Subject": str(uuid4())}
    async with client:
        path, thread = await _open(client, alice)
        other, other_thread = await _open(client, bob)
        url = path + "/proposals"
        body = _body(FULL)
        for headers, status in (
            ({}, 401),
            ({**alice, "Authorization": "Bearer " + uuid4().hex}, 401),
            ({"Authorization": alice["Authorization"]}, 400),
            (bob, 404),
        ):
            assert (await client.post(url, headers=headers, json=body)).status_code == status
        unknown = f"/api/v1/coach/conversations/{uuid4()}/proposals"
        assert (await client.post(unknown, headers=alice, json=body)).status_code == 404
        with monkeypatch.context() as config:
            config.setenv("AGENTHUB_COACH_AGENT_ID", str(uuid4()))
            assert (await client.post(url, headers=alice, json=body)).status_code == 404
        first = _proposal(await client.post(url, headers=alice, json=body), thread, FULL)
        assert (await client.post(url, headers=bob, json=body)).status_code == 404
        assert (await client.delete(path, headers=bob)).status_code == 404
        for _ in range(2):
            assert (await client.delete(path, headers=alice)).status_code == 204
        for payload in (body, _body(PIN)):
            assert (await client.post(url, headers=alice, json=payload)).status_code == 404
        second = await client.post(other + "/proposals", headers=bob, json=body)
        assert _proposal(second, other_thread, FULL) != first
        await _check_activity(db_factory, model, thread)


async def test_concurrent_retries_and_conflicting_commands(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        url = path + "/proposals"
        body = _body(SYNC)

        async def send(payload):
            return await client.post(url, headers=headers, json=payload)

        replies = await asyncio.gather(*(send(body) for _ in range(5)))
        ids = {_proposal(reply, thread, SYNC) for reply in replies}
        assert len(ids) == 1
        assert (await send({**body, "input_text": FULL})).status_code == 409
        assert _proposal(await send(body), thread, SYNC) in ids

        fresh = _body(SYNC)
        contenders = [fresh, {**fresh, "input_text": FULL}]
        race = await asyncio.gather(*(send(item) for item in contenders))
        assert sorted(r.status_code for r in race) == [200, 409]
        for item, reply in zip(contenders, race, strict=True):
            retry = await send(item)
            assert retry.status_code == reply.status_code
            if reply.status_code == 200:
                assert _proposal(reply, thread, item["input_text"]) not in ids
                assert retry.json() == reply.json()
        async with db_factory() as session:
            tokens = await session.scalars(
                select(CoachRequest.client_token).where(CoachRequest.thread_id == thread)
            )
            assert set(tokens) == {body["client_token"], fresh["client_token"]}
        await _check_activity(db_factory, model, thread)


async def test_chat_and_proposal_cannot_share_token_even_with_identical_text(
    db_factory, monkeypatch
):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        proposals, turns = path + "/proposals", path + "/turns/stream"
        body = _body(PIN)
        first = await client.post(proposals, headers=headers, json=body)
        _proposal(first, thread, PIN)
        assert (await client.post(turns, headers=headers, json=body)).status_code == 409
        assert (await client.post(proposals, headers=headers, json=body)).json() == first.json()
        await _check_activity(db_factory, model, thread)

        chat = _body(PIN)
        chats = [await _submit(client, headers, path, chat)]
        assert (await client.post(proposals, headers=headers, json=chat)).status_code == 409
        assert await _submit(client, headers, path, chat) == chats[0]

        race = _body(SYNC)
        proposal, turn = await asyncio.gather(
            client.post(proposals, headers=headers, json=race),
            client.post(turns, headers=headers, json=race),
        )
        assert sorted([proposal.status_code, turn.status_code]) == [200, 409]
        if proposal.status_code == 200:
            _proposal(proposal, thread, SYNC)
        else:
            assert "event: run.completed" in turn.text
            chats.append(
                (UUID(turn.headers["x-agenthub-run-id"]), UUID(turn.headers["x-agenthub-turn-id"]))
            )
        await _check_activity(db_factory, model, thread, chats=chats)


async def test_reject_quoted_composite_and_non_user_inputs(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        url = path + "/proposals"
        for command in (
            "请解释题目",
            f"{PIN}，然后{SYNC}",
            f"{SYNC}\n{PIN}",
            f"「{FULL}」",
            f"> {PIN}",
            f"模型回复：{FULL}",
            f"历史消息：{SYNC}",
            f"```\n{PIN}\n```",
        ):
            response = await client.post(url, headers=headers, json=_body(command))
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "COACH_ACTION_UNSUPPORTED"

        valid = _body(PIN)
        invalid = [
            _body(text)
            for text in (
                "",
                "x" * 301,
                "把第0题加入明日学习计划",
                "将第100000001题标记为薄弱",
                "把每日学习目标设置为0轮",
                "把每日学习目标设置为51轮",
                "把每日学习目标设置为1.5轮",
            )
        ]
        invalid.extend(
            [
                {},
                {"input_text": PIN},
                {"client_token": uuid4().hex},
                {**valid, "input_text": 146},
                *(
                    {**valid, "client_token": token}
                    for token in ("A" * 32, "a" * 31, "g" * 32, "a" * 33)
                ),
            ]
        )
        for key, value in (
            ("role", "assistant"),
            ("history", [{"role": "user", "content": FULL}]),
            ("model_output", FULL),
            ("page_context", {"selected_text": FULL}),
            ("practice_snapshot", FULL),
            ("learning_context", {}),
            ("study_mode", "auto"),
            ("tool_name", "sync_leetcode"),
            ("arguments", {"full": True}),
            ("subject_id", str(uuid4())),
            ("proposal_id", str(uuid4())),
        ):
            invalid.append({**valid, key: value})
        for payload in invalid:
            response = await client.post(url, headers=headers, json=payload)
            assert response.status_code == 422, response.text
            assert "proposal_id" not in response.json()
        await _check_activity(db_factory, model, thread)
