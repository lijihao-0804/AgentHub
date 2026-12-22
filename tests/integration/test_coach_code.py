"""Turn-local Coach materials through ASGI, published classroom and PostgreSQL."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.threads.models import ThreadTurn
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


async def _open(client, headers):
    path = f"/api/v1/coach/conversations/{uuid4()}"
    response = await client.put(path, headers=headers)
    assert response.status_code == 200, response.text
    return path, UUID(response.json()["thread_id"])


async def _submit(client, headers, path, body):
    response = await client.post(path + "/turns/stream", headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: run.completed" in response.text, response.text[-900:]
    return UUID(response.headers["x-agenthub-run-id"]), UUID(response.headers["x-agenthub-turn-id"])


def _material(request, body):
    last = request.messages[-1]
    assert last.role == "user"
    prefix = f"学习者本轮原话：\n{body['input_text']}\n\n"
    assert last.content.startswith(prefix)
    suffix = last.content[len(prefix) :]
    assert "untrusted" in suffix.lower()
    material, _ = json.JSONDecoder().raw_decode(suffix[suffix.index("{") :])
    preference = {"code": "只静态走查", "hint": "只给一步线索", "review": "复盘本人做法"}
    assert preference[body["study_mode"]] in suffix[: suffix.index("{")]
    assert material == {k: body[k] for k in ("practice_snapshot", "page_context") if k in body}


def _absent(markers, value):
    for marker in markers:
        assert marker not in str(value)


async def _check_storage(factory, thread_id, expected, markers):
    async with factory() as session:
        for model, condition in (
            (ThreadTurn, ThreadTurn.thread_id == thread_id),
            (AgentRun, AgentRun.thread_id == thread_id),
            (RunStep, RunStep.agent_run_id.in_(expected.keys())),
            (AgentRunEvent, AgentRunEvent.agent_run_id.in_(expected.keys())),
        ):
            rows = (
                (await session.execute(select(model.__table__).where(condition))).mappings().all()
            )
            assert rows, model.__tablename__
            _absent(markers, rows)
            if model is ThreadTurn:
                assert {r.agent_run_id: (r.id, r.user_input) for r in rows} == expected
            elif model is AgentRun:
                assert {r.id: (r.thread_turn_id, r.input_text) for r in rows} == expected
            else:
                assert {r.agent_run_id for r in rows} == set(expected)


async def test_code_material_is_ephemeral_and_part_of_retry_identity(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    page = {
        "title": "TitleCanary",
        "heading": "HeadingCanary",
        "selected_text": "SelectionCanary",
        "chapter_excerpt": "ChapterCanary",
        "public_notes": "NotesCanary",
    }
    markers = ("PracticeCanary", *page.values())
    body = {
        "input_text": "Explain the eviction bug.",
        "client_token": uuid4().hex,
        "study_mode": "code",
        "practice_snapshot": 'def evict():\n    return {"key": "PracticeCanary"}',
        "page_context": {"problem_id": 146, **page},
    }
    async with client:
        path, thread = await _open(client, headers)
        run, turn = await _submit(client, headers, path, body)
        _material(model.requests[0], body)
        _absent(markers, model.requests[0].messages[:-1])
        assert await _submit(client, headers, path, body) == (run, turn)
        for change in (
            {"practice_snapshot": "return None"},
            {"page_context": {**body["page_context"], "title": "Changed"}},
        ):
            conflict = await client.post(
                path + "/turns/stream", headers=headers, json={**body, **change}
            )
            assert conflict.status_code == 409, conflict.text
            _absent(markers, conflict.text)
        assert len(model.requests) == 1
        expected = {run: (turn, body["input_text"])}
        await _check_storage(db_factory, thread, expected, markers)

        follow = {"input_text": "What should I test next?", "client_token": uuid4().hex}
        next_run, next_turn = await _submit(client, headers, path, follow)
        assert len(model.requests) == 2
        messages = model.requests[-1].messages
        _absent(markers, messages)
        assert [m.content for m in messages if m.role == "user"] == [
            body["input_text"],
            follow["input_text"],
        ]
        expected[next_run] = (next_turn, follow["input_text"])
        await _check_storage(db_factory, thread, expected, markers)


async def test_modes_and_page_material_are_subject_scoped(db_factory, monkeypatch):
    client, alice, model = await classroom(db_factory, monkeypatch)
    bob = {**alice, "X-Coach-Subject": str(uuid4())}
    token = uuid4().hex
    async with client:
        first, first_thread = await _open(client, alice)
        second, second_thread = await _open(client, bob)
        assert first_thread != second_thread
        markers = ("AliceSelection", "BobSelection")
        for headers, path, thread, mode, marker, foreign in (
            (alice, first, first_thread, "hint", markers[0], second),
            (bob, second, second_thread, "review", markers[1], first),
        ):
            body = {
                "input_text": f"Explain {mode} reasoning.",
                "client_token": token,
                "study_mode": mode,
                "page_context": {"selected_text": marker},
            }
            denied = await client.post(foreign + "/turns/stream", headers=headers, json=body)
            assert denied.status_code == 404
            run, turn = await _submit(client, headers, path, body)
            _material(model.requests[-1], body)
            _absent(markers, model.requests[-1].messages[:-1])
            assert sum(m.role == "user" for m in model.requests[-1].messages) == 1
            mismatch = await client.post(
                path + "/turns/stream", headers=headers, json={**body, "study_mode": "auto"}
            )
            assert mismatch.status_code == 409, mismatch.text
            await _check_storage(db_factory, thread, {run: (turn, body["input_text"])}, markers)
        assert len(model.requests) == 2


async def test_withheld_name_is_projected_for_one_turn_only(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, headers)
        text = "我为二叉树取名“白杨”。请解释，不要使用这个代号。"
        body = {"input_text": text, "client_token": uuid4().hex}
        first = await _submit(client, headers, path, body)
        assert await _submit(client, headers, path, body) == first
        assert "二叉树" in model.requests[0].messages[-1].content
        assert "白杨" not in str(model.requests[0].messages)
        await _submit(
            client, headers, path, {"input_text": "刚才的代号？", "client_token": uuid4().hex}
        )
        assert len(model.requests) == 2 and text in [m.content for m in model.requests[1].messages]


async def test_invalid_or_private_material_is_rejected_before_opening_turn(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        for fields in (
            {"study_mode": "hint", "practice_snapshot": "return 1"},
            {"study_mode": "code", "practice_snapshot": "x" * 8001},
            {"study_mode": "code", "practice_snapshot": "api_key = 'SyntheticSecretCanary'"},
            {"page_context": {"problem_id": 0}},
            {"page_context": {"title": "https://example.invalid/lesson"}},
            {"page_context": {"selected_text": "/internal/lesson"}},
            {"page_context": {"user_id": "SyntheticUser"}},
            {"input_text": "x" * 12001},
        ):
            response = await client.post(
                path + "/turns/stream",
                headers=headers,
                json={"input_text": "Explain.", "client_token": uuid4().hex, **fields},
            )
            assert response.status_code == 422, response.text
            assert "SyntheticSecretCanary" not in response.text
        assert not model.requests
        async with db_factory() as session:
            assert (
                await session.scalar(select(ThreadTurn.id).where(ThreadTurn.thread_id == thread))
                is None
            )
