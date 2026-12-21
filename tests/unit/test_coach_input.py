import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn

BASE = {"input_text": "本题提示", "client_token": "0123456789abcdef" * 2}
LIMITS = {
    "title": 200,
    "heading": 300,
    "selected_text": 2_000,
    "chapter_excerpt": 2_000,
    "public_notes": 1_500,
}


def test_original_request_and_modes_without_attachments():
    turn = CoachTurn.model_validate(BASE)
    assert turn.study_mode == "auto"
    assert turn.evidence() == {}
    for mode in ("auto", "hint", "review", "code"):
        expected = {} if mode == "auto" else {"study_mode": mode}
        assert CoachTurn(**BASE, study_mode=mode).evidence() == expected


def test_evidence_preserves_only_supplied_extensions():
    extensions = {
        "study_mode": "code",
        "practice_snapshot": "    return 1\n",
        "page_context": {"problem_id": 146, "selected_text": "  O(1)  "},
    }
    turn = CoachTurn.model_validate({**BASE, **extensions})
    assert turn.evidence() == extensions
    assert CoachTurn(**BASE, page_context={"title": "LRU"}).evidence() == {
        "page_context": {"title": "LRU"}
    }


@pytest.mark.parametrize("field,limit", LIMITS.items())
def test_page_text_bounds(field, limit):
    page = {field: "题" * limit}
    assert CoachTurn(**BASE, page_context=page).evidence() == {"page_context": page}
    for invalid in ("题" * (limit + 1), "", " \t\n", None, 1, True, [], {}):
        with pytest.raises(ValidationError):
            CoachTurn(**BASE, page_context={field: invalid})


@pytest.mark.parametrize("field,limit", [("input_text", 12_000), ("practice_snapshot", 8_000)])
def test_turn_text_bounds(field, limit):
    data = {**BASE, "study_mode": "code", field: "x" * limit}
    assert getattr(CoachTurn.model_validate(data), field) == data[field]
    for invalid in ("x" * (limit + 1), "", "\u3000\n", None, 1, True, b"code", {}):
        with pytest.raises(ValidationError):
            CoachTurn.model_validate({**data, field: invalid})


@pytest.mark.parametrize("mode", ["auto", "review", "hint"])
def test_snapshot_requires_code(mode):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, study_mode=mode, practice_snapshot="return 0")


@pytest.mark.parametrize(
    "extra",
    [
        {"study_mode": "CODE"},
        {"study_mode": False},
        {"study_mode": None},
        {"client_token": "A" * 32},
        {"client_token": "a" * 31},
        {"client_token": "0" * 33},
        {"client_token": b"a" * 32},
        {"page_context": None},
        {"page_context": {}},
        {"page_context": []},
        {"subject_id": "abc"},
        {"learner_id": 123},
        {"conversation_id": "abc"},
        {"page_context": {"user_id": "abc"}},
        {"page_context": {"title": "LRU", "url": "example"}},
        {"page_context": {"path": "internal"}},
        {"page_context": {"client_token": BASE["client_token"]}},
    ],
)
def test_strict_contract(extra):
    with pytest.raises(ValidationError):
        CoachTurn.model_validate({**BASE, **extra})


@pytest.mark.parametrize("problem_id", [None, 0, -1, 1.0, True, "146"])
def test_problem_id_is_strict_positive_integer(problem_id):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, page_context={"problem_id": problem_id})


@pytest.mark.parametrize(
    "text",
    [
        "见 [说明](https://example.org)",
        "//example.org/path",
        "路径：/opt/private",
        r"C:\private\notes",
        "../internal/file",
        "learner_id=123",
        '{"userId": "123"}',
        "学员编号：123",
    ],
)
def test_disallow_page_references_and_identity_labels(text):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, page_context={"public_notes": text})
