"""Synthetic signed Coach POST through the real verified_oral selector and renderer."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from apps.api.routes import coach
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import PROJECT_REQUEST, cited_probe
from packages.core.project_readings import REQUEST, VerifiedReadings, decision
from scripts.night_oral import evaluate
from tests.unit.test_coach_grant import NOW, _signed, scope

__all__ = ["scope"]
pytestmark = pytest.mark.asyncio

_PERSONAL = (
    "【S5】本人：计量时长呢，7分钟就是上限。回查件数起码13件。"
    "【S8】本人：计量时长最后核实是480秒。"
    "【S2】本人：复查结束后看表，回查件数刚好13件。"
)
_MIXED = (
    "【S5】本人：核查整组。计量时长呢，7分钟就是上限。回查件数起码13件。"
    "【S8】团队：计量时长最后核实是480秒。"
    "【S2】团队：复查结束后看表，回查件数刚好13件。"
)
_APPROVE = (
    "【S5】【S8】【S2】只核对项目口径，暂不判断个人贡献。"
    "对照第一项指标的预期与记录，你会先查哪个环节来定位可能的偏差？"
)
_VETO = "这些数据是否来自同一对象、版本和批次？"


def _body(scope, raw, *, issued=NOW, expires=NOW + 60):
    grant = _signed(
        scope, issued_at=issued, expires_at=expires, facts={"project": {"material": raw}}
    )
    return {
        "input_text": PROJECT_REQUEST,
        "client_token": scope["client_token"],
        "learning_context": grant.model_dump(mode="json", exclude_none=True),
    }


@pytest_asyncio.fixture
async def api(scope, monkeypatch):
    app = FastAPI()
    app.include_router(coach.router)
    app.state.settings = coach.Settings.model_construct(coach_project_strategy="verified_oral")
    access = SimpleNamespace(context=object(), subject_id=scope["subject_id"], agent_id=uuid4())
    app.dependency_overrides[coach.scoped_access] = lambda: access

    @app.exception_handler(AgentHubError)
    async def error(request, exc):
        return Response(status_code=exc.status_code)

    # 204 is only the observation point before execution. PG covers actual SSE.
    reserve, submit = AsyncMock(), AsyncMock(return_value=Response(status_code=204))
    monkeypatch.setattr(coach, "get_db_session_factory", lambda _: None)
    monkeypatch.setattr(coach.CoachBindings, "require", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    path = f"/api/v1/coach/conversations/{scope['conversation_id']}/turns/stream"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", trust_env=False
    ) as client:

        async def post(body):
            return (await client.post(path, json=body)).status_code

        yield SimpleNamespace(post=post, reserve=reserve, submit=submit)


@pytest.mark.parametrize("raw,role", [(_PERSONAL, "personal"), (_MIXED, "project")])
@pytest.mark.parametrize("draft", ["A", "B"])
async def test_readings_route_matches_replay(api, scope, raw, role, draft):
    body = _body(scope, raw)
    assert await api.post(body) == 204
    api.reserve.assert_awaited_once()
    api.submit.assert_awaited_once()
    turn = api.submit.await_args.kwargs
    source = turn["project_source"]
    assert isinstance(source, VerifiedReadings)
    assert source.reading().scope == role
    offline = evaluate(raw, "I", draft)
    assert offline["path"] == "readings" and offline["dispatch"] is True
    assert turn["model_task"] == offline["task"] == PROJECT_REQUEST + "\n" + REQUEST
    assert turn["material_text"] == offline["data"]
    data = json.loads(turn["material_text"])
    assert data["配对[指标,[记录序号,原文读数]]"] == [
        ["计量时长", [1, "480秒"]],
        ["回查件数", [2, "13件"]],
    ]
    for marker in (
        raw,
        "【S5】",
        "【S8】",
        "【S2】",
        body["learning_context"]["signature"],
        str(scope["subject_id"]),
        str(scope["conversation_id"]),
        scope["client_token"],
    ):
        assert marker not in offline["message"]
    expected = _APPROVE if draft == "A" else _VETO
    assert cited_probe(source, draft) == offline["reply"] == expected
    if draft == "A":
        assert offline["attribution"] == role
        assert offline["status"] == ["N", "Y"] and offline["effective_vote"] == "1,2"
    else:
        assert decision(source, draft) is None and offline["status"] is None


@pytest.mark.parametrize("draft", ["A。", "A\nB", "A 理由", "1,2", '["A"]', "a"])
async def test_no_prefix_or_legacy_vote_can_approve(api, scope, draft):
    assert await api.post(_body(scope, _MIXED)) == 204
    source = api.submit.await_args.kwargs["project_source"]
    assert isinstance(source, VerifiedReadings)
    assert decision(source, draft) is None
    assert cited_probe(source, draft) == _VETO


@pytest.mark.parametrize(
    "case,code",
    [
        ("subject", 403),
        ("conversation", 403),
        ("token", 403),
        ("expired", 403),
        ("tamper", 403),
        ("withdrawn", 422),
        ("unsigned", 422),
        ("mixed_view", 422),
    ],
)
async def test_grant_denied_before_reservation(api, scope, case, code):
    body = _body(scope, _PERSONAL)
    if case in ("subject", "conversation"):
        body = _body(scope | {case + "_id": uuid4()}, _PERSONAL)
    elif case == "token":
        body["client_token"] = uuid4().hex
    elif case == "expired":
        body = _body(scope, _PERSONAL, issued=NOW - 80, expires=NOW - 1)
    elif case == "tamper":
        body["learning_context"]["facts"]["project"]["material"] = _MIXED
    elif case == "withdrawn":
        body = _body(scope, _MIXED + "我撤回授权。")
    elif case == "unsigned":
        del body["learning_context"]
    else:
        body["presentation"] = "interactive-v1"
    assert await api.post(body) == code
    api.reserve.assert_not_awaited()
    api.submit.assert_not_awaited()


async def test_renewal_keeps_digest_but_role_change_does_not(api, scope):
    for body in (
        _body(scope, _MIXED),
        _body(scope, _MIXED, issued=NOW - 10),
        _body(scope, _MIXED.replace("本人：", "团队：")),
    ):
        assert await api.post(body) == 204
    first, renewed, changed = [call.kwargs["digest"] for call in api.reserve.await_args_list]
    assert first == renewed != changed
