"""Wire contract for a one-turn interactive selection, before source authorization."""

import json
from uuid import UUID

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn, ViewEvent

RUN = "abcdef01-2345-4678-9234-56789abcdef0"
EVENT = {"run_id": RUN, "block": 0, "frame": 0}
BASE = {"input_text": "为什么选择这一步？", "client_token": "a" * 32}
TURN = {**BASE, "presentation": "interactive-v1", "view_event": EVENT}
ARRAY = {"type": "example", "kind": "array", "input": [-999, 0, 999]}
BINARY = {"type": "example", "kind": "binary_search", "input": [], "target": 999}
WINDOW = {"type": "example", "kind": "sliding_window", "input": ""}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"block": 3, "frame": 4095},
        {"cue": "𠮷" * 120},
        {"sample": ARRAY},
        {"sample": BINARY},
        {"sample": BINARY | {"input": [-999, 0, 0, 999], "target": -999}},
        {"sample": WINDOW},
        {"sample": WINDOW | {"input": "中a0" * 4}},
    ],
)
def test_event_round_trip_outside_evidence(fields):
    event = EVENT | fields
    turn = CoachTurn.model_validate_json(json.dumps(TURN | {"view_event": event}))
    assert turn.view_event.model_dump(mode="json", exclude_none=True) == event
    assert turn.evidence() == {}
    assert RUN not in repr(turn.view_event)
    assert "view_event" not in repr(turn)


@pytest.mark.parametrize(
    "value",
    [RUN.upper(), RUN.replace("-", ""), "{" + RUN + "}", str(UUID(int=0)), UUID(RUN), "z" * 36],
)
def test_run_id_requires_canonical_non_nil_string(value):
    with pytest.raises(ValidationError):
        ViewEvent.model_validate(EVENT | {"run_id": value})


@pytest.mark.parametrize("field", ["run_id", "block", "frame"])
def test_required_fields(field):
    with pytest.raises(ValidationError):
        ViewEvent.model_validate({k: v for k, v in EVENT.items() if k != field})


@pytest.mark.parametrize(
    "fields",
    [
        {"block": -1},
        {"block": 4},
        {"frame": -1},
        {"frame": 4096},
        {"block": False},
        {"frame": True},
        {"frame": "0"},
        {"block": 1.0},
        {"sample": None},
        {"cue": None},
        {"sample": ARRAY, "cue": "选取"},
        {"thread_id": RUN},
        {"steps": []},
        {"type": "animation"},
    ],
)
def test_strict_selection_fields(fields):
    with pytest.raises(ValidationError):
        CoachTurn.model_validate_json(json.dumps(TURN | {"view_event": EVENT | fields}))


@pytest.mark.parametrize(
    "cue",
    ["", " 前进", "x\n", "a\u200bb", "𠮷" * 121, "[[ui:none]]", "https://example.invalid", 1],
)
def test_cue_must_be_a_safe_label(cue):
    with pytest.raises(ValidationError):
        ViewEvent(**EVENT, cue=cue)


@pytest.mark.parametrize(
    "sample",
    [
        {"type": "example", "kind": "array"},
        {"type": "example", "kind": "graph", "input": [1]},
        {"type": "animation", "problem_id": 146},
        ARRAY | {"target": 1},
        ARRAY | {"input": []},
        ARRAY | {"input": [True]},
        ARRAY | {"input": [1.0]},
        ARRAY | {"input": [1000]},
        ARRAY | {"input": [0] * 13},
        BINARY | {"input": [1, 0]},
        BINARY | {"target": False},
        BINARY | {"target": None},
        {"type": "example", "kind": "binary_search", "input": []},
        WINDOW | {"input": "１"},
        WINDOW | {"input": "a" * 13},
        WINDOW | {"cue": "文本"},
    ],
)
def test_sample_must_be_a_complete_supported_example(sample):
    with pytest.raises(ValidationError):
        ViewEvent(**EVENT, sample=sample)


@pytest.mark.parametrize(
    "fields",
    [
        {"view_event": None},
        {"presentation": "teaching-v1"},
        {"study_mode": "hint", "teaching_step": "demo"},
        {"study_mode": "review"},
        {"study_mode": "code", "practice_snapshot": "x"},
        {"page_context": {"problem_id": 146}},
        {"page_context": {"title": "公开题目"}},
        {
            "learning_context": {
                "subject_id": RUN,
                "conversation_id": RUN,
                "client_token": BASE["client_token"],
                "issued_at": 1,
                "expires_at": 61,
                "facts": {
                    "progress": {"problem_id": 1, "rounds": 0, "submits": 0, "ac_submits": 0}
                },
                "signature": "b" * 64,
            }
        },
    ],
)
def test_selection_is_standalone(fields):
    with pytest.raises(ValidationError):
        CoachTurn.model_validate(TURN | fields)


def test_selection_requires_explicit_renderer():
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, view_event=EVENT)
    assert CoachTurn(**BASE).model_dump(mode="json", exclude_defaults=True) == BASE
