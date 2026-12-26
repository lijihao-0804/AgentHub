"""Anonymous selection, including abstention and the exact model input."""

import json
import time
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from apps.api.coach_repository import (
    Clarification,
    Recommendation,
    Snapshot,
    read_snapshot,
    recommend,
)
from packages.agent_runtime.context_budget import ContextBudgetPolicy, ContextCategory
from packages.core.errors.exceptions import AgentHubError

STRONG = dict(code="R20", language="go", size=2, recent=1, commits=2, prs=1, tests=2)
RECENT = dict(code="R01", language="python", size=3, recent=3, commits=3, prs=0, tests=0)
EMPTY = dict(code="R02", language="go", size=0)


def snapshot(*rows, **fields):
    return dict(expires_at=int(time.time()) + 90, candidates=list(rows)) | fields


def budget():
    return ContextBudgetPolicy(profiles=[SimpleNamespace(max_tokens=128, max_context_tokens=4096)])


def choose(*rows, **fields):
    return recommend(Snapshot.model_validate(snapshot(*rows, **fields)), budget())


@pytest.mark.parametrize("rows", list(permutations([RECENT, STRONG, EMPTY])))
def test_verified_changes_outweigh_activity_and_order(rows):
    assert choose(*rows) == Recommendation(candidate="R20")


def test_rank_depends_on_the_evidence_and_user_language_only():
    assert choose(RECENT, STRONG, target_language="python") == Recommendation(candidate="R01")
    assert choose(RECENT, STRONG, target_language="java") == Clarification(reason="no_match")
    assert choose(RECENT | {"code": "R07"}, STRONG | {"code": "R01"}) == Recommendation(
        candidate="R01"
    )
    assert choose(RECENT, STRONG | {"prs": 0, "tests": 0}) == Recommendation(candidate="R01")
    assert choose(RECENT, STRONG | {"size": 0}) == Recommendation(candidate="R01")


def test_weak_differences_and_missing_evidence_do_not_break_ties():
    assert choose(EMPTY, {"code": "R08", "language": "unknown"}) == Clarification(
        reason="insufficient"
    )
    assert choose({"code": "R03", "language": "go", "size": 3}) == Clarification(
        reason="insufficient"
    )
    near = STRONG | {"code": "R02", "size": 3, "recent": 2, "language": "rust"}
    assert choose(STRONG, near) == Clarification(reason="ambiguous")
    assert choose(STRONG, near | {"recent": 1}) == Clarification(reason="ambiguous")
    assert choose(STRONG) == Recommendation(candidate="R20")


def test_one_candidate_still_needs_evidence_and_a_matching_language():
    candidate = {"code": "R04", "language": "python"}
    for stats in ({"size": 3, "recent": 0}, {"tests": 1}, {"commits": 1}, {"prs": 1}):
        assert choose(candidate | stats) == Recommendation(candidate="R04")
        assert choose(candidate | stats, target_language="java") == Clarification(reason="no_match")
    for stats in ({}, {"size": 3}, {"recent": 3}, {"size": 0, "tests": 2}):
        assert choose(candidate | stats) == Clarification(reason="insufficient")


def test_push_rank_only_resolves_a_unique_minimum_within_the_leading_group():
    older = STRONG | {"push_rank": 20}
    newest = RECENT | {"push_rank": 1}
    near = STRONG | {"code": "R07", "push_rank": 3, "recent": 2}
    options = {"tie_break": "latest_push"}
    assert choose(older, newest, **options) == Recommendation(candidate="R20")
    assert choose(older, near) == Clarification(reason="ambiguous")
    for order in permutations((older, newest, near)):
        assert choose(*order, **options) == Recommendation(candidate="R07", reason="latest_push")
    tied = [STRONG | {"code": f"R{i:02}", "push_rank": r} for i, r in enumerate((1, 1, 3), 1)]
    for order in permutations(tied):
        assert choose(*order, **options) == Clarification(reason="ambiguous")
    assert choose(older, near | {"push_rank": 20}, **options) == Clarification(reason="ambiguous")
    assert choose(STRONG, near, **options) == Clarification(reason="ambiguous")
    assert choose(near, STRONG, **options) == Clarification(reason="ambiguous")
    assert choose(older, near, RECENT, **options) == Clarification(reason="ambiguous")
    assert choose(older, near, RECENT, target_language="go", **options) == Recommendation(
        candidate="R07", reason="latest_push"
    )
    assert choose(EMPTY | {"push_rank": 1}, **options) == Clarification(reason="insufficient")
    assert choose({"language": "java", "code": "R01", "push_rank": 1}, **options) == Clarification(
        reason="insufficient"
    )
    assert choose(near, target_language="java", **options) == Clarification(reason="no_match")
    assert choose(STRONG, **options) == Recommendation(candidate="R20")


def test_only_numeric_evidence_enters_the_budget_and_a_partial_set_is_never_ranked():
    guard = Mock(wraps=budget())
    value = Snapshot.model_validate(
        snapshot(RECENT | {"push_rank": 1}, STRONG | {"push_rank": 2}, tie_break="latest_push")
    )
    assert recommend(value, guard) == Recommendation(candidate="R20")
    guard.admit.assert_called_once()
    args, kwargs = guard.admit.call_args
    assert kwargs == {"categories": [ContextCategory.CURRENT_USER_TASK]}
    (message,) = args[0]
    assert json.loads(message.content) == [[3, 3, 0, 0], [1, 2, 1, 2]]
    guard.admit.return_value = SimpleNamespace(messages=())
    with pytest.raises(AgentHubError) as error:
        recommend(value, guard)
    assert error.value.status_code == 503


def request(*chunks, extra=()):
    parts = iter(enumerate(chunks, 1))

    async def receive():
        number, part = next(parts)
        return {"type": "http.request", "body": part, "more_body": number < len(chunks)}

    headers = [(b"content-type", b"application/json"), *extra]
    return Request({"type": "http", "headers": headers}, receive)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        snapshot(),
        snapshot(STRONG, STRONG),
        snapshot(STRONG, target_language="unknown"),
        snapshot(STRONG, target_language=None),
        snapshot(STRONG, tie_break=None),
        snapshot(STRONG, tie_break=True),
        snapshot(STRONG, tie_break="latest_update"),
        *(snapshot(STRONG | {"push_rank": v}) for v in (0, 21, -1, True, 1.0, "1", None)),
        snapshot(STRONG | {"pushed_at": 123}),
        snapshot(STRONG, expires_at=True),
        snapshot(STRONG, expires_at=str(int(time.time()) + 90)),
        snapshot(STRONG | {"language": "owner/name"}),
        snapshot(STRONG | {"code": "R21"}),
        snapshot(STRONG | {"code": "R1"}),
        snapshot(STRONG | {"code": "R00"}),
        snapshot(STRONG | {"code": "R01\n"}),
        snapshot(STRONG | {"code": "Ｒ０１"}),
        snapshot(STRONG | {"code": "R01/project"}),
        snapshot(STRONG | {"name": "hidden"}),
        snapshot(STRONG | {"size": -1}),
        snapshot(STRONG | {"recent": 4}),
        snapshot(STRONG | {"commits": 1.0}),
        snapshot(STRONG | {"prs": "3"}),
        snapshot(STRONG | {"tests": None}),
        snapshot(STRONG | {"tests": True}),
    ],
)
async def test_strict_anonymous_input(value):
    with pytest.raises(AgentHubError) as error:
        await read_snapshot(request(json.dumps(value).encode()))
    assert error.value.status_code == 422
    assert error.value.message == "Request validation failed."


@pytest.mark.asyncio
async def test_bounded_json_duplicate_members_and_expiry(monkeypatch):
    now = int(time.time())
    rows = [STRONG | {"code": f"R{i:02}"} for i in range(1, 21)]
    data = json.dumps(snapshot(*rows, expires_at=now + 120)).encode()
    value = await read_snapshot(request(data[:100], data[100:]))
    assert len(value.candidates) == 20
    for malformed in (
        request(data.replace(b'"code":', b'"code":"hidden","code":', 1)),
        request(data.replace(b'"candidates":', b'"candidates":[], "candidates":')),
        request(data, b" " * 4096),
        request(b"[" * 2000),
        request(b"\xff"),
        request(data, extra=[(b"content-type", b"text/plain")]),
        request(data, extra=[(b"content-encoding", b"gzip")]),
    ):
        with pytest.raises(AgentHubError) as error:
            await read_snapshot(malformed)
        assert error.value.status_code == 422
    with monkeypatch.context() as local:
        local.setattr(time, "time", lambda: now + 120)
        with pytest.raises(AgentHubError) as error:
            recommend(value, budget())
        assert error.value.status_code == 422
