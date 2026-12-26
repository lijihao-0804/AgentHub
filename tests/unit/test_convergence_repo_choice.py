"""DEV01/02 selection boundary, using anonymous synthetic features and no services."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from apps.api import coach_repository as choice
from apps.api.coach_auth import CoachAccess
from apps.api.coach_input import CoachTurn
from apps.api.routes import coach
from packages.agent_runtime.context_budget import ContextBudgetPolicy
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import PROJECT_REQUEST

_NOW = 1_900_000_000
_STRONG = dict(code="R17", language="python", commits=3, tests=3, prs=2)
_OTHER = dict(code="R04", language="go", commits=1)


def _snapshot(*rows, **fields):
    return dict(expires_at=_NOW + 90, candidates=list(rows)) | fields


def _request(body):
    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode()}

    return Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(choice, "time", SimpleNamespace(time=lambda: _NOW))
    profile = SimpleNamespace(max_tokens=128, max_context_tokens=4096)
    return Mock(wraps=ContextBudgetPolicy(profiles=[profile]))


@pytest.mark.parametrize("reverse", [True, False])
def test_anonymous_pair_reuses_codes_without_inheriting_previous_choice(budget, reverse):
    def choose(first, second):
        pair = [first, second]
        if reverse:
            pair.reverse()
        return choice.recommend(choice.Snapshot.model_validate(_snapshot(*pair)), budget)

    assert choose(_STRONG, _OTHER) == choice.Recommendation(candidate="R17")
    assert choose(_STRONG, _STRONG | {"code": "R04"}) == choice.Clarification(reason="ambiguous")
    assert choose(_OTHER | {"code": "R17"}, _STRONG | {"code": "R04"}) == choice.Recommendation(
        candidate="R04"
    )
    for call in budget.admit.call_args_list:
        (message,) = call.args[0]
        vectors = json.loads(message.content)
        assert len(vectors) == 2
        assert all(len(row) == 4 and all(type(x) is int for x in row) for row in vectors)


def test_duplicate_code_cannot_hide_behind_a_language_filter(budget):
    snapshot = choice.Snapshot.model_validate(
        _snapshot(_STRONG, _OTHER | {"code": "R17"}, target_language="python")
    )
    with pytest.raises(AgentHubError) as exc:
        choice.recommend(snapshot, budget)
    assert exc.value.status_code == 422
    budget.admit.assert_not_called()


def test_expiry_during_ranking_cannot_return_a_choice(budget, monkeypatch):
    clock = Mock(side_effect=[_NOW, _NOW + 90])
    monkeypatch.setattr(choice.time, "time", clock)
    snapshot = choice.Snapshot.model_validate(_snapshot(_STRONG, _OTHER))
    with pytest.raises(AgentHubError) as exc:
        choice.recommend(snapshot, budget)
    assert exc.value.status_code == 422
    budget.admit.assert_called_once()


@pytest.fixture
def endpoint(monkeypatch, budget):
    # Exercise the actual route and CoachBindings.require against read-only doubles.
    binding = SimpleNamespace(
        subject_id=uuid4(),
        agent_id=uuid4(),
        actor_id=uuid4(),
        workspace_id=uuid4(),
        conversation_id=uuid4(),
        thread_id=uuid4(),
        revoked_at=None,
    )
    context = SimpleNamespace(
        organization=SimpleNamespace(org_role="MEMBER"),
        workspace_role="DEVELOPER",
        workspace_id=str(binding.workspace_id),
        user_id=str(binding.actor_id),
        execution_origin="API",
        permissions={"agent_run"},
    )
    access = CoachAccess(context, binding.subject_id, binding.agent_id)
    thread = SimpleNamespace(agent_id=binding.agent_id, created_by=binding.actor_id)
    factory = MagicMock()
    session = SimpleNamespace(get=AsyncMock(return_value=binding))
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(coach, "get_db_session_factory", lambda request: factory)
    resolve = AsyncMock(return_value=(thread, uuid4()))
    monkeypatch.setattr(
        coach, "coach_threads", lambda factory: SimpleNamespace(resolve_agent_version=resolve)
    )
    monkeypatch.setattr(coach, "require_coach_version", AsyncMock(return_value=object()))
    monkeypatch.setattr(coach.ContextBudgetPolicy, "from_frozen_spec", lambda spec: budget)
    pin = Mock()
    monkeypatch.setattr(coach, "pin_delivery", pin)
    for name in ("submit_coach_turn", "reserve_request", "get_coach_runtime", "run_admission"):
        monkeypatch.setattr(coach, name, Mock(side_effect=AssertionError(name)))
    response = Response()

    async def invoke(body):
        return await coach.choose_repository(
            binding.conversation_id, _request(body), response, access
        )

    yield SimpleNamespace(
        invoke=invoke,
        binding=binding,
        context=context,
        thread=thread,
        get=session.get,
        response=response,
        pin=pin,
        resolve=resolve,
    )
    factory.begin.assert_not_called()
    for name in ("submit_coach_turn", "reserve_request", "get_coach_runtime", "run_admission"):
        getattr(coach, name).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("tied", [True, False])
async def test_route_returns_only_advice_and_never_a_project_grant(endpoint, tied):
    second = _STRONG | {"code": "R04"} if tied else _OTHER
    advice = await endpoint.invoke(_snapshot(_STRONG, second))
    assert advice.model_dump() == (
        dict(decision="clarify", candidate=None, reason="ambiguous")
        if tied
        else dict(decision="recommend", candidate="R17", reason="evidence")
    )
    assert endpoint.response.headers["cache-control"] == "no-store"
    assert endpoint.get.await_count == 2
    endpoint.pin.assert_called_once()
    for grant in (advice.model_dump(), advice.candidate, None):
        with pytest.raises(ValidationError):
            CoachTurn(input_text=PROJECT_REQUEST, client_token="a" * 32, learning_context=grant)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["subject", "workspace", "actor", "agent", "viewer", "revoked", "late_revocation"]
)
async def test_unbound_or_revoked_pair_cannot_be_delivered(endpoint, budget, fault):
    if fault == "viewer":
        endpoint.context.workspace_role = "VIEWER"
    elif fault == "revoked":
        endpoint.binding.revoked_at = _NOW
    elif fault == "late_revocation":
        revoked = SimpleNamespace(**(vars(endpoint.binding) | {"revoked_at": _NOW}))
        endpoint.get.side_effect = [endpoint.binding, revoked]
    elif fault == "actor":
        endpoint.thread.created_by = uuid4()
    else:
        setattr(endpoint.binding, fault + "_id", uuid4())
    with pytest.raises(AgentHubError) as exc:
        await endpoint.invoke(_snapshot(_STRONG, _OTHER))
    assert exc.value.status_code == 404
    assert budget.admit.call_count == int(fault == "late_revocation")
    endpoint.pin.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["repository_id", "mapping", "source", "question", "must", "forbid", "path", "token"]
)
async def test_private_mapping_and_dev_labels_never_enter_ranking(endpoint, budget, field):
    marker = "SyntheticOnly"
    for body in (
        _snapshot(_STRONG, _OTHER, **{field: marker}),
        _snapshot(_STRONG, _OTHER | {field: marker}, target_language="python"),
    ):
        with pytest.raises(AgentHubError) as exc:
            await endpoint.invoke(body)
        assert exc.value.status_code == 422 and marker not in str(exc.value)
    endpoint.get.assert_not_awaited()
    budget.admit.assert_not_called()
    endpoint.pin.assert_not_called()
