"""Site-signed profile snapshots through Coach ASGI, PostgreSQL and a fake model."""

import json
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import ThreadTurn
from tests.integration.test_coach_code import _absent, _check_storage, _open, _submit
from tests.integration.test_coach_learning import PROGRESS, QUEUE, _signed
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

QUESTION = "请根据我最近7天的学习记录，给我今天的练习建议。"
PROFILE = {
    "date": "2026-12-22",
    "days": 7,
    "goal": 3,
    "minutes": 30,
    "submits": 9,
    "ac_submits": 4,
    "previous_submits": 6,
    "previous_ac_submits": 3,
    "independent": 1,
    "assisted": 2,
    "due": 2,
    "topic": "链表",
    "topic_submits": 4,
    "topic_ac_submits": 1,
    "error": "boundary",
    "problem_id": 206,
    "reason": "due",
}
MARKERS = ("topic_ac_submits", "previous_ac_submits", "learning_facts.profile")


def _body(token, grant):
    return {
        "input_text": QUESTION,
        "study_mode": "auto",
        "client_token": token,
        "learning_context": grant,
    }


def _check_projection(request, headers, grant):
    messages = request.messages
    last = messages[-1]
    assert last.role == "user" and last.content.count(QUESTION) == 1
    material = [json.loads(line) for line in last.content.splitlines() if line.startswith("{")]
    assert material == [{"learning_facts": grant["facts"]}]
    _absent(MARKERS, messages[:-1])
    _absent(
        (
            headers["Authorization"].split()[1],
            grant["subject_id"],
            grant["conversation_id"],
            grant["client_token"],
            grant["signature"],
            str(grant["issued_at"]),
            str(grant["expires_at"]),
        ),
        messages,
    )


async def test_profile_is_turn_local_and_replay_requires_unchanged_verified_facts(
    db_factory, monkeypatch
):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        token = uuid4().hex
        now = int(time.time())
        facts = {"profile": PROFILE}
        grant = _signed(headers, path, token, facts=facts, issued_at=now - 15, expires_at=now + 45)
        body = _body(token, grant)
        run, turn = await _submit(client, headers, path, body)
        _check_projection(model.requests[0], headers, grant)
        assert await _submit(client, headers, path, body) == (run, turn)
        renewed = _signed(headers, path, token, facts=facts)
        assert grant["signature"] != renewed["signature"]
        assert await _submit(client, headers, path, _body(token, renewed)) == (run, turn)

        changed = {"profile": {**PROFILE, "minutes": 15}}
        stale = _signed(headers, path, token, facts=facts, issued_at=now - 61, expires_at=now - 1)
        for attempt, expected in (
            (_body(token, stale), 403),
            (_body(token, renewed) | {"input_text": QUESTION + "。"}, 409),
            (_body(token, {**renewed, "facts": changed}), 403),
            (_body(token, _signed(headers, path, token, facts=changed)), 409),
            ({"input_text": QUESTION, "client_token": token}, 409),
        ):
            response = await client.post(path + "/turns/stream", headers=headers, json=attempt)
            assert response.status_code == expected, response.text
            _absent((*MARKERS, token, grant["signature"], renewed["signature"]), response.text)
        assert len(model.requests) == 1

        target = f"{path}/runs/{run}"
        status = await client.get(target, headers=headers)
        assert status.status_code == 200
        assert status.json()["status"] == "SUCCEEDED" and status.json()["model_step_count"] == 1
        replay = await client.get(target + "/stream?after_sequence=0", headers=headers)
        assert replay.status_code == 200 and "event: run.completed" in replay.text
        markers = (*MARKERS, grant["signature"], renewed["signature"])
        _absent(markers, (status.text, replay.text))

        follow = {"input_text": "换个话题，解释哈希冲突。", "client_token": uuid4().hex}
        next_run, next_turn = await _submit(client, headers, path, follow)
        assert len(model.requests) == 2
        history = model.requests[-1].messages
        _absent((*markers, "learning_facts"), history)
        assert [m.content for m in history if m.role == "user"] == [QUESTION, follow["input_text"]]
        expected = {run: (turn, QUESTION), next_run: (next_turn, follow["input_text"])}
        await _check_storage(db_factory, thread, expected, markers)
        async with db_factory() as session:
            ledger = (
                (
                    await session.execute(
                        select(CoachRequest.__table__).where(CoachRequest.thread_id == thread)
                    )
                )
                .mappings()
                .all()
            )
            assert len(ledger) == 2
            assert {row.client_token for row in ledger} == {token, follow["client_token"]}
            _absent(markers, ledger)


async def test_quoted_facts_stay_in_history_only_until_conversation_revocation(
    db_factory, monkeypatch
):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, headers)
        token = uuid4().hex
        facts = {"profile": PROFILE | {"previous_submits": 83174926}}
        grant = _signed(headers, path, token, facts=facts)
        quote = "上个周期提交 83174926 次。"
        model.answer = quote
        run, _ = await _submit(client, headers, path, _body(token, grant))
        model.answer = "请先独立尝试。"
        follow = {"input_text": "给我一个建议。", "client_token": uuid4().hex}
        await _submit(client, headers, path, follow)
        assert any(
            m.role == "assistant" and quote in m.content for m in model.requests[-1].messages
        )
        assert (await client.delete(path, headers=headers)).status_code == 204
        assert (await client.put(path, headers=headers)).status_code == 404
        for suffix in (f"/runs/{run}", f"/runs/{run}/stream?after_sequence=0"):
            denied = await client.get(path + suffix, headers=headers)
            assert denied.status_code == 404 and "83174926" not in denied.text
        retry = await client.post(path + "/turns/stream", headers=headers, json=follow)
        assert retry.status_code == 404 and len(model.requests) == 2
        # A fresh binding for the same subject cannot recall a revoked quotation.
        new, _ = await _open(client, headers)
        await _submit(client, headers, new, follow)
        assert len(model.requests) == 3
        _absent(("83174926", "learning_facts", QUESTION), model.requests[-1].messages)


async def test_invalid_profiles_are_rejected_before_reservation(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        token = uuid4().hex
        url = path + "/turns/stream"
        facts = {"profile": PROFILE}
        for invalid in (
            {**facts, "progress": PROGRESS},
            {**facts, "queue": QUEUE},
            {"profile": {**PROFILE, "due": 0}},
            {"profile": {**PROFILE, "topic_ac_submits": 5}},
            {"profile": {**PROFILE, "assisted": True}},
            {"profile": {**PROFILE, "username": "ProfileOwnerCanary"}},
        ):
            grant = _signed(headers, path, token, facts=invalid)
            response = await client.post(url, headers=headers, json=_body(token, grant))
            assert response.status_code == 422, response.text
            _absent((*MARKERS, "ProfileOwnerCanary", grant["signature"]), response.text)
        grant = _signed(headers, path, token, facts=facts)
        for extra in (
            {"study_mode": "review"},
            {"page_context": {"problem_id": 206}},
            {"presentation": "teaching-v1"},
            {"study_mode": "code", "practice_snapshot": "print(1)"},
        ):
            response = await client.post(
                url, headers=headers, json={**_body(token, grant), **extra}
            )
            assert response.status_code == 422, response.text
        for invalid in (
            {**grant, "signature": "0" * 64},
            _signed(headers, path, token, facts=facts, subject_id=str(uuid4())),
            _signed(headers, path, token, facts=facts, conversation_id=str(uuid4())),
            _signed(headers, path, uuid4().hex, facts=facts),
        ):
            response = await client.post(url, headers=headers, json=_body(token, invalid))
            assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"
        assert not model.requests
        async with db_factory() as session:
            for table in (CoachRequest, ThreadTurn, AgentRun):
                rows = await session.scalars(
                    select(table.thread_id).where(table.thread_id == thread)
                )
                assert rows.first() is None


async def test_two_subjects_share_a_token_but_not_profile_access_or_revocation(
    db_factory, monkeypatch
):
    client, alice, model = await classroom(db_factory, monkeypatch)
    bob = {**alice, "X-Coach-Subject": str(uuid4())}
    token = uuid4().hex
    async with client:
        first, a_thread = await _open(client, alice)
        second, b_thread = await _open(client, bob)
        assert first != second and a_thread != b_thread
        a_facts = {"profile": {**PROFILE, "previous_submits": 83174926}}
        b_facts = {"profile": {**PROFILE, "previous_submits": 92476183}}
        a_grant = _signed(alice, first, token, facts=a_facts)
        b_grant = _signed(bob, second, token, facts=b_facts)
        a_run, a_turn = await _submit(client, alice, first, _body(token, a_grant))
        b_run, b_turn = await _submit(client, bob, second, _body(token, b_grant))
        assert a_run != b_run and a_turn != b_turn
        _check_projection(model.requests[0], alice, a_grant)
        _check_projection(model.requests[1], bob, b_grant)
        _absent(("92476183",), model.requests[0].messages)
        _absent(("83174926",), model.requests[1].messages)
        markers = (*MARKERS, "83174926", "92476183", a_grant["signature"], b_grant["signature"])

        target = f"{first}/runs/{a_run}"
        replay = target + "/stream?after_sequence=0"
        for endpoint in (target, replay, f"{second}/runs/{a_run}"):
            denied = await client.get(endpoint, headers=bob)
            assert denied.status_code == 404
            _absent(markers, denied.text)
        for path, code in ((first, 404), (second, 403)):
            denied = await client.post(
                path + "/turns/stream", headers=bob, json=_body(token, a_grant)
            )
            assert denied.status_code == code
        assert (await client.delete(first, headers=bob)).status_code == 404
        assert (await client.delete(first, headers=alice)).status_code == 204
        for endpoint in (target, replay):
            assert (await client.get(endpoint, headers=alice)).status_code == 404
        for key in (token, uuid4().hex):
            fresh = _signed(alice, first, key, facts=a_facts)
            denied = await client.post(
                first + "/turns/stream", headers=alice, json=_body(key, fresh)
            )
            assert denied.status_code == 404
        assert await _submit(client, bob, second, _body(token, b_grant)) == (b_run, b_turn)
        assert len(model.requests) == 2
        await _check_storage(db_factory, a_thread, {a_run: (a_turn, QUESTION)}, markers)
        await _check_storage(db_factory, b_thread, {b_run: (b_turn, QUESTION)}, markers)
