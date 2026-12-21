import json
from copy import deepcopy
from uuid import UUID

import pytest
from pydantic import ValidationError

from apps.api.coach_learning import LearningGrant

MAX = 100_000_000
PROGRESS = {"problem_id": MAX, "rounds": 0, "submits": MAX, "ac_submits": MAX}
QUEUE = {"date": "2024-02-29", "overdue": 2, "due_today": 3, "problem_ids": [MAX, 3, 8, 2, 1]}
GRANT = {
    "subject_id": "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa",
    "conversation_id": "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb",
    "client_token": "ab" * 16,
    "issued_at": 1_700_000_000,
    "expires_at": 1_700_000_090,
    "facts": {"progress": PROGRESS, "queue": QUEUE},
    "signature": "cd" * 32,
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


@pytest.mark.parametrize(
    "facts",
    [
        GRANT["facts"],
        {"progress": {**PROGRESS, "ac_submits": 0, "submits": 0}},
        {"queue": {**QUEUE, "overdue": 0, "due_today": 0, "problem_ids": []}},
    ],
)
@pytest.mark.parametrize("ttl", [1, 90])
def test_exact_wire_roundtrip_without_verification(facts, ttl):
    payload = {**GRANT, "facts": facts, "expires_at": GRANT["issued_at"] + ttl}
    raw = canonical(payload)
    grant = LearningGrant.model_validate_json(raw)
    assert canonical(grant.model_dump(mode="json", exclude_none=True)) == raw


@pytest.mark.parametrize("path", [(), ("facts",), ("facts", "progress"), ("facts", "queue")])
def test_closed_objects_required_fields_and_no_explicit_nulls(path):
    payload = deepcopy(GRANT)
    obj = payload
    for key in path:
        obj = obj[key]
    for key, value in list(obj.items()):
        obj[key] = None
        with pytest.raises(ValidationError):
            LearningGrant.model_validate(payload)
        del obj[key]
        if path != ("facts",):
            with pytest.raises(ValidationError):
                LearningGrant.model_validate(payload)
        obj[key] = value
    obj["extra"] = 1
    with pytest.raises(ValidationError):
        LearningGrant.model_validate(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"facts": {}},
        {"facts": {"queue": {}}},
        {"facts": {"progress": {}}},
        {"subject_id": GRANT["subject_id"].upper()},
        {"subject_id": UUID(GRANT["subject_id"])},
        {"conversation_id": "b" * 32},
        {"conversation_id": str(UUID(int=0))},
        {"client_token": "A" * 32},
        {"client_token": "a" * 31},
        {"signature": "A" * 64},
        {"signature": "g" * 64},
        {"signature": "a" * 63},
        {"signature": "a" * 65},
        {"signature": b"a" * 64},
        {"issued_at": True, "expires_at": 2},
        {"issued_at": str(GRANT["issued_at"])},
        {"expires_at": float(GRANT["expires_at"])},
        {"expires_at": GRANT["issued_at"] - 1},
        {"expires_at": GRANT["issued_at"]},
        {"expires_at": GRANT["issued_at"] + 91},
    ],
)
def test_invalid_grant(change):
    with pytest.raises(ValidationError):
        LearningGrant.model_validate({**GRANT, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"problem_id": 0},
        {"problem_id": MAX + 1},
        {"rounds": -1},
        {"rounds": True},
        {"submits": MAX - 1},
        {"submits": MAX + 1},
        {"ac_submits": "1"},
    ],
)
def test_invalid_progress(change):
    with pytest.raises(ValidationError):
        LearningGrant.model_validate({**GRANT, "facts": {"progress": {**PROGRESS, **change}}})


@pytest.mark.parametrize(
    "change",
    [
        {"date": "2025-02-29"},
        {"date": "20240229"},
        {"date": "2024-W09-4"},
        {"overdue": MAX + 1},
        {"due_today": -1},
        {"due_today": 3.0},
        {"due_today": 2},
        {"problem_ids": [1, 1]},
        {"problem_ids": [1, 2, 3, 4, 5, 6], "overdue": 6},
        {"problem_ids": [True]},
        {"problem_ids": [0]},
        {"problem_ids": [MAX + 1]},
        {"problem_ids": (1, 2)},
    ],
)
def test_invalid_queue(change):
    with pytest.raises(ValidationError):
        LearningGrant.model_validate({**GRANT, "facts": {"queue": {**QUEUE, **change}}})
