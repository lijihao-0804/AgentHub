"""Site-signed learning snapshots through ASGI, PostgreSQL and a synthetic classroom."""

import hashlib
import hmac
import json
import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import ThreadTurn
from tests.integration.test_coach_code import _absent, _check_storage, _open, _submit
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

PROGRESS = {"problem_id": 146, "rounds": 7, "submits": 81376429, "ac_submits": 3}
QUEUE = {"date": "2026-12-21", "overdue": 2, "due_today": 1, "problem_ids": [146, 93276184]}
FACTS = {"progress": PROGRESS, "queue": QUEUE}
MARKERS = ("81376429", "93276184", "LearningPageCanary")


def _signed(headers, path, token, **changes):
    # Independent wire implementation, deliberately not using the platform serializer.
    now = int(time.time())
    unsigned = {
        "subject_id": headers["X-Coach-Subject"],
        "conversation_id": path.rsplit("/", 1)[1],
        "client_token": token,
        "issued_at": now,
        "expires_at": now + 90,
        "facts": FACTS,
        **changes,
    }
    canonical = json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = os.environ["AGENTHUB_COACH_LEARNING_KEY"].encode()
    mac = hmac.new(key, b"coach-learning-v1\n" + canonical.encode(), hashlib.sha256)
    return {**unsigned, "signature": mac.hexdigest()}


def _body(token, grant):
    return {
        "input_text": "请复盘我的本题进度和到期队列。",
        "study_mode": "review",
        "client_token": token,
        "page_context": {"problem_id": 146, "selected_text": "LearningPageCanary"},
        "learning_context": grant,
    }


async def test_facts_only_for_one_turn_and_renewal_reuses_run(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        token = uuid4().hex
        now = int(time.time())
        grant = _signed(headers, path, token, issued_at=now - 15, expires_at=now + 75)
        body = _body(token, grant)
        run, turn = await _submit(client, headers, path, body)
        messages = model.requests[0].messages
        last = messages[-1]
        assert last.role == "user"
        assert last.content.startswith(f"学习者本轮原话：\n{body['input_text']}\n\n")
        assert "站点记录只取本轮材料最外层的 learning_facts" in last.content.split("<UNTRUSTED_")[0]
        material, _ = json.JSONDecoder().raw_decode(last.content[last.content.index("{") :])
        assert material == {"page_context": body["page_context"], "learning_facts": FACTS}
        _absent(MARKERS, messages[:-1])
        private = (
            headers["Authorization"].split()[1],
            grant["subject_id"],
            grant["conversation_id"],
            token,
            grant["signature"],
            str(grant["issued_at"]),
            str(grant["expires_at"]),
        )
        _absent(private, messages)

        renewed = _signed(headers, path, token)
        assert renewed["signature"] != grant["signature"]
        assert await _submit(client, headers, path, _body(token, renewed)) == (run, turn)
        for changed in (
            {**FACTS, "progress": {**PROGRESS, "rounds": 8}},
            {**FACTS, "queue": {**QUEUE, "due_today": 2}},
        ):
            other = _signed(headers, path, token, facts=changed)
            response = await client.post(
                path + "/turns/stream", headers=headers, json=_body(token, other)
            )
            assert response.status_code == 409, response.text
            _absent((*MARKERS, *private), response.text)
        assert len(model.requests) == 1

        follow = {"input_text": "下一步应该做什么？", "client_token": uuid4().hex}
        next_run, next_turn = await _submit(client, headers, path, follow)
        assert len(model.requests) == 2
        history = model.requests[-1].messages
        _absent((*MARKERS, *private, "learning_facts"), history)
        assert [m.content for m in history if m.role == "user"] == [
            body["input_text"],
            follow["input_text"],
        ]
        expected = {run: (turn, body["input_text"]), next_run: (next_turn, follow["input_text"])}
        await _check_storage(
            db_factory, thread, expected, (*MARKERS, grant["signature"], renewed["signature"])
        )


async def test_invalid_learning_never_reserves_or_dispatches(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        token = uuid4().hex
        now = int(time.time())
        grant = _signed(headers, path, token)
        cases = [
            _signed(headers, path, token, issued_at=now - 91, expires_at=now - 1),
            _signed(headers, path, token, issued_at=now + 60, expires_at=now + 120),
            _signed(headers, path, token, subject_id=str(uuid4())),
            _signed(headers, path, token, conversation_id=str(uuid4())),
            _signed(headers, path, uuid4().hex),
            _signed(headers, path, token, facts={"progress": {**PROGRESS, "problem_id": 147}}),
            {**grant, "signature": "0" * 64},
            {**grant, "facts": {**FACTS, "queue": {**QUEUE, "overdue": 5}}},
        ]
        errors = set()
        for invalid in cases:
            response = await client.post(
                path + "/turns/stream", headers=headers, json=_body(token, invalid)
            )
            assert response.status_code == 403, response.text
            error = response.json()["error"]
            errors.add((error["code"], error["message"]))
            _absent((*MARKERS, token, invalid["signature"]), response.text)
        assert len(errors) == 1
        for malformed in (
            None,
            {},
            _signed(headers, path, token, facts={}),
            _signed(headers, path, token, facts={"progress": None}),
        ):
            response = await client.post(
                path + "/turns/stream", headers=headers, json=_body(token, malformed)
            )
            assert response.status_code == 422, response.text
        assert not model.requests
        async with db_factory() as session:
            for table in (CoachRequest, ThreadTurn, AgentRun):
                assert (
                    await session.scalar(select(table.thread_id).where(table.thread_id == thread))
                    is None
                )


async def test_revocation_blocks_signed_retry_and_run_access(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, thread = await _open(client, headers)
        token = uuid4().hex
        body = _body(token, _signed(headers, path, token))
        url = path + "/turns/stream"
        run, turn = await _submit(client, headers, path, body)
        target = f"{path}/runs/{run}"
        replay = target + "/stream?after_sequence=0"
        for endpoint in (target, replay):
            response = await client.get(endpoint, headers=headers)
            assert response.status_code == 200
            _absent(MARKERS, response.text)
        # A previously successful token must still authenticate its grant on retry.
        now = int(time.time())
        stale = _signed(headers, path, token, issued_at=now - 91, expires_at=now - 1)
        denied = await client.post(url, headers=headers, json=_body(token, stale))
        assert denied.status_code == 403
        for _ in range(2):
            assert (await client.delete(path, headers=headers)).status_code == 204
        for method, endpoint in (
            ("PUT", path),
            ("GET", target),
            ("GET", replay),
            ("POST", target + "/cancel"),
        ):
            denied = await client.request(method, endpoint, headers=headers)
            assert denied.status_code == 404
        for key in (token, uuid4().hex):
            fresh = _body(key, _signed(headers, path, key))
            denied = await client.post(url, headers=headers, json=fresh)
            assert denied.status_code == 404
        assert len(model.requests) == 1
        await _check_storage(db_factory, thread, {run: (turn, body["input_text"])}, MARKERS)
