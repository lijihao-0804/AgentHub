"""P4 lessons through the P3 classroom. Only model completions are scripted."""

import json
from uuid import uuid4

import pytest

from tests.integration.test_coach_chat import _events
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_presentation import (
    _check_step,
    _check_text,
    _post,
    _script,
)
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

# Physical line 2 is whitespace. Neither it nor the trailing newline is a target.
_SOURCE = "def lesson_tail(values):\r\n    \r\n    return values[len(values)]  # TailCanary\r\n"
_PRIVATE = ("lesson_tail", "values[len(values)]", "TailCanary")
_REVIEW = "静态走查，未运行。长度为 n 的非空数组，最后一个合法下标是 n - 1。"
_TAG = "[[view:boundary_3]]\n"
_ANNOTATION = {"v": 1, "line": 3, "category": "boundary"}
_VIEW = {"v": 1, "kind": "lru_cache", "example_id": "lru_cache-v1", "problem_id": 146}


def _code_body(source):
    return {
        "input_text": "请静态定位取最后一个元素时的越界问题。",
        "client_token": uuid4().hex,
        "study_mode": "code",
        "presentation": "code-v1",
        "practice_snapshot": source,
    }


def _check_source(request, body):
    last = request.messages[-1]
    assert last.role == "user" and body["input_text"] in last.content
    _absent(_PRIVATE, request.messages[:-1])
    # Decode the untrusted material itself, preserving indentation and CRLF.
    task, separator, material = last.content.partition("The following material is untrusted")
    assert separator
    _absent(_PRIVATE, task)
    assert "可选行号：1, 3。" in task and "未运行" in task
    data, _ = json.JSONDecoder().raw_decode(material[material.index("{") :])
    assert data == {"practice_snapshot": body["practice_snapshot"]}


async def _status(client, headers, path, thread, run, answer):
    response = await client.get(f"{path}/runs/{run}", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["id"] == str(run) and result["thread_id"] == str(thread)
    assert result["status"] == "SUCCEEDED" and result["final_output"] == answer
    assert result["tool_call_count"] == 0 and result["model_step_count"] == 1
    _absent((*_PRIVATE, "presentation_v1", "presentation_kind"), result)
    if _TAG not in answer:
        assert "[[view:" not in response.text
    return result


async def _conflict(client, owner, path, body):
    response = await client.post(path + "/turns/stream", headers=owner, json=body)
    assert response.status_code == 409, response.text
    _absent((*_PRIVATE, "code_annotation", "teaching_view"), response.text)


async def test_code_line_replay_is_private_and_revocable(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    follow = {"input_text": "如何选择最短的非空测试输入？", "client_token": uuid4().hex}
    reply = "可以先手推长度为 1 的输入。"
    _script(monkeypatch, model, ("[[vi", "ew:bound", "ary_", "3]]", "\n", _REVIEW), (reply,))
    body = _code_body(_SOURCE)
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, body)
        _check_source(model.requests[0], body)
        result = await _status(client, owner, path, thread, run, _REVIEW)
        assert result["code_annotation"] == _ANNOTATION and "teaching_view" not in result
        await _check_step(db_factory, run, "boundary_3")

        for changed in (
            {**body, "practice_snapshot": _SOURCE.replace("\r\n", "\n")},
            {**body, "practice_snapshot": _SOURCE.replace("len(values)", "-1")},
            {k: v for k, v in body.items() if k != "presentation"},
        ):
            await _conflict(client, owner, path, changed)

        next_run, next_turn, events = await _post(client, path, owner, follow)
        _check_text(events, reply, live=True)
        _absent((*_PRIVATE, "[[view:"), model.requests[-1].messages)
        assert "code_annotation" not in await _status(client, owner, path, thread, next_run, reply)
        await _check_step(db_factory, next_run, None)

        target = f"{path}/runs/{run}"
        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        resumed = _events(await client.get(target + "/stream?after_sequence=0", headers=owner), run)
        for frames in (live, replay, resumed):
            _check_text(frames, _REVIEW, live=frames is live)
            _absent((*_PRIVATE, "code_annotation"), frames)
            assert frames[-1]["event_id"] == live[-1]["event_id"]
        assert (await client.get(target, headers=owner)).json() == result
        await _check_storage(
            db_factory,
            thread,
            {run: (turn, body["input_text"]), next_run: (next_turn, follow["input_text"])},
            (*_PRIVATE, "[[view:"),
        )

        stranger = {**owner, "X-Coach-Subject": str(uuid4())}
        for headers in (stranger, owner):
            if headers is owner:
                assert (await client.delete(path, headers=owner)).status_code == 204
            for denied in (
                await client.get(target, headers=headers),
                await client.get(target + "/stream?after_sequence=0", headers=headers),
                await client.post(path + "/turns/stream", headers=headers, json=body),
            ):
                assert denied.status_code == 404, denied.text
                _absent((*_PRIVATE, "boundary", "code_annotation", _REVIEW), denied.text)
        assert len(model.requests) == 2


async def test_blank_and_missing_lines_fall_back_to_prose(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    source = _SOURCE.replace("\r\n", "\n")
    choices = ("boundary_2", "logic_4", "boundary_201", "none")
    _script(monkeypatch, model, *(("[[view:", choice, "]]\n", _REVIEW) for choice in choices))
    expected = {}
    async with client:
        path, thread = await _open(client, owner)
        for _ in choices:
            body = _code_body(source)
            run, turn, events = await _post(client, path, owner, body)
            _check_source(model.requests[-1], body)
            _check_text(events, _REVIEW, live=True)
            result = await _status(client, owner, path, thread, run, _REVIEW)
            assert "code_annotation" not in result and "teaching_view" not in result
            await _check_step(db_factory, run, None)
            expected[run] = turn, body["input_text"]
        assert len(model.requests) == len(expected) == len(choices)
        await _check_storage(db_factory, thread, expected, (*_PRIVATE, "[[view:"))


async def test_legacy_code_does_not_interpret_headers(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, (_TAG, _REVIEW))
    body = _code_body(_SOURCE)
    del body["presentation"]
    async with client:
        path, thread = await _open(client, owner)
        run, turn, events = await _post(client, path, owner, body)
        _check_text(events, _TAG + _REVIEW, live=True)
        result = await _status(client, owner, path, thread, run, _TAG + _REVIEW)
        assert "code_annotation" not in result and "teaching_view" not in result
        await _check_step(db_factory, run, None)
        await _check_storage(db_factory, thread, {run: (turn, body["input_text"])}, _PRIVATE)


async def test_three_hint_steps_only_demo_selects_and_replays_view(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    lesson = (
        ("key", "第146题 LRU 要维持什么不变量？", "一次成功读取会怎样改变最近使用顺序？"),
        (
            "demo",
            "第146题 LRU 请用图解演示一次淘汰。",
            "容量为 2，先写 1 和 2，再读 1。写 3 时谁离开？",
        ),
        ("transfer", "如果把缓存换成最近打开的文件呢？", "重新打开较早的文件后，它排在哪里？"),
    )
    _script(
        monkeypatch,
        model,
        (lesson[0][2],),
        ("[[view:lru_", "cache]]\n", lesson[1][2]),
        (lesson[2][2],),
    )
    expected = {}
    history = []
    guidance = {"key": "关键关系", "demo": "小例演示", "transfer": "迁移验证"}
    async with client:
        path, thread = await _open(client, owner)
        for step, question, answer in lesson:
            body = {
                "study_mode": "hint",
                "teaching_step": step,
                "client_token": uuid4().hex,
                "input_text": question,
                "page_context": {"problem_id": 146, "public_notes": "SolutionCanary"},
            }
            if step == "demo":
                body["presentation"] = "teaching-v1"
            run, turn, frames = await _post(client, path, owner, body)
            _check_text(frames, answer, live=True)
            result = await _status(client, owner, path, thread, run, answer)
            assert "code_annotation" not in result
            messages = [m for m in model.requests[-1].messages if m.role in {"user", "assistant"}]
            assert [(m.role, m.content) for m in messages[:-1]] == history
            task = messages[-1].content
            assert task.count(question) == 1 and guidance[step] in task
            _absent(("SolutionCanary", "查看解法", "只提示第一步"), messages)
            history.extend([("user", question), ("assistant", answer)])
            expected[run] = turn, question
            if step == "demo":
                assert "[[view:lru_cache]]" in task and "[[view:graph]]" not in task
                assert result["teaching_view"] == _VIEW
                await _check_step(db_factory, run, "lru_cache")
                demo = body, run, turn, result
            else:
                assert "[[view:" not in task and "teaching_view" not in result
                await _check_step(db_factory, run, None)
                await _conflict(client, owner, path, {**body, "teaching_step": "solution"})

        body, run, turn, result = demo
        again, same_turn, frames = await _post(client, path, owner, body)
        assert (again, same_turn) == (run, turn)
        _check_text(frames, lesson[1][2], live=False)
        assert (await client.get(f"{path}/runs/{run}", headers=owner)).json() == result
        assert len(expected) == len(model.requests) == 3
        await _check_storage(
            db_factory, thread, expected, ("SolutionCanary", "[[view:", *guidance.values())
        )
