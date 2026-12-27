"""Use the site wire encoding independently of AgentHub's canonical JSON helper."""

import hashlib
import hmac
import json
from uuid import UUID, uuid4

import pytest

from apps.api.coach_grant import verify_learning
from apps.api.coach_learning import LearningGrant
from packages.core.errors.exceptions import AgentHubError

NOW = 1_800_000_000
KEY = "test-coach-token-" * 3
PROGRESS = {"problem_id": 146, "rounds": 2, "submits": 5, "ac_submits": 3}
QUEUE = {"date": "2027-01-15", "overdue": 1, "due_today": 1, "problem_ids": [146, 20]}


@pytest.fixture
def scope(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", KEY)
    monkeypatch.setattr("apps.api.coach_grant.time.time", lambda: NOW)
    return {
        "subject_id": uuid4(),
        "conversation_id": uuid4(),
        "client_token": uuid4().hex,
        "problem_id": 146,
    }


def _signed(scope, *, prefix=b"coach-learning-v1\n", **changes):
    payload = {
        "subject_id": str(scope["subject_id"]),
        "conversation_id": str(scope["conversation_id"]),
        "client_token": scope["client_token"],
        "issued_at": NOW,
        "expires_at": NOW + 90,
        "facts": {"queue": QUEUE, "progress": PROGRESS},
        **changes,
    }
    return LearningGrant.model_validate({**payload, "signature": _signature(payload, prefix)})


def _signature(payload, prefix=b"coach-learning-v1\n"):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(KEY.encode(), prefix + raw, hashlib.sha256).hexdigest()


def _assert_denied(grant, scope):
    with pytest.raises(AgentHubError) as error:
        verify_learning(grant, **scope)
    exc = error.value
    assert (exc.status_code, exc.code, exc.message) == (403, "FORBIDDEN", "Coach access denied.")


@pytest.mark.parametrize(
    "facts",
    [
        {"progress": PROGRESS},
        {"queue": QUEUE},
        {"queue": QUEUE, "progress": PROGRESS},
        {"queue": {"date": "2027-01-15", "overdue": 0, "due_today": 0, "problem_ids": []}},
    ],
)
def test_only_supplied_facts_survive_renewal(scope, facts):
    original = _signed(scope, facts=facts, issued_at=NOW - 89, expires_at=NOW + 1)
    renewed = _signed(scope, facts=facts, issued_at=NOW + 5, expires_at=NOW + 95)
    assert original.signature != renewed.signature
    assert verify_learning(original, **scope) == verify_learning(renewed, **scope) == facts


def test_no_page_problem_or_no_progress_needs_no_match(scope):
    assert verify_learning(_signed(scope), **(scope | {"problem_id": None}))["progress"] == PROGRESS
    grant = _signed(scope, facts={"queue": QUEUE}, expires_at=NOW + 1)
    assert verify_learning(grant, **(scope | {"problem_id": 99})) == {"queue": QUEUE}


@pytest.mark.parametrize(
    ("issued", "expires"),
    [
        (-90, 0),
        (-90, -1),
        (6, 90),
    ],
)
def test_reject_signed_invalid_times(scope, issued, expires):
    _assert_denied(_signed(scope, issued_at=NOW + issued, expires_at=NOW + expires), scope)


@pytest.mark.parametrize(("issued", "expires"), [(0, 91), (1, 1), (2, 1)])
def test_lifetime_checked_even_if_wire_validation_bypassed(scope, issued, expires):
    grant = _signed(scope).model_copy(
        update={"issued_at": NOW + issued, "expires_at": NOW + expires}
    )
    payload = grant.model_dump(mode="json", exclude={"signature"})
    _assert_denied(grant.model_copy(update={"signature": _signature(payload)}), scope)


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("subject_id", UUID(int=1)),
        ("conversation_id", UUID(int=2)),
        ("client_token", "f" * 32),
        ("problem_id", 20),
    ],
)
def test_reject_wrong_request_binding(scope, field, other):
    _assert_denied(_signed(scope), scope | {field: other})


def test_reject_modified_facts_time_signature_and_domain(scope):
    grant = _signed(scope)
    changed = _signed(scope, facts={"progress": dict(PROGRESS, rounds=3)})
    _assert_denied(changed.model_copy(update={"signature": grant.signature}), scope)
    _assert_denied(grant.model_copy(update={"expires_at": NOW + 80}), scope)
    _assert_denied(grant.model_copy(update={"signature": "0" * 64}), scope)
    _assert_denied(_signed(scope, prefix=b""), scope)


@pytest.mark.parametrize("token", [None, "", "other-key" * 5])
def test_reject_missing_empty_or_rotated_key(scope, monkeypatch, token):
    grant = _signed(scope)
    if token is None:
        monkeypatch.delenv("AGENTHUB_COACH_LEARNING_KEY")
    else:
        monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", token)
    _assert_denied(grant, scope)
