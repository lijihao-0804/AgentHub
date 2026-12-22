"""Wire-level privacy and capability tests for interactive presentation."""

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn

BASE = {"client_token": "a" * 32, "input_text": "请用动画解释这一步。"}
INTERACTIVE = {**BASE, "presentation": "interactive-v1"}
DEMO = {"study_mode": "hint", "teaching_step": "demo"}


@pytest.mark.parametrize("mode", [{}, DEMO])
def test_renderer_preference_does_not_become_evidence(mode):
    page = {"problem_id": 146, "title": "LRU", "heading": "示例", "public_notes": "容量为二"}
    assert CoachTurn(**INTERACTIVE, **mode).evidence() == mode
    turn = CoachTurn(**INTERACTIVE, **mode, page_context=page)
    assert turn.evidence() == {**mode, "page_context": page}


@pytest.mark.parametrize("mode", [{}, DEMO])
def test_interactive_rejects_otherwise_valid_personal_grant(mode):
    grant = {
        "subject_id": "11111111-1111-4111-8111-111111111111",
        "conversation_id": "22222222-2222-4222-8222-222222222222",
        "client_token": BASE["client_token"],
        "issued_at": 1,
        "expires_at": 61,
        "facts": {"progress": {"problem_id": 146, "rounds": 1, "submits": 1, "ac_submits": 0}},
        "signature": "b" * 64,
    }
    CoachTurn(**BASE, learning_context=grant)
    with pytest.raises(ValidationError):
        CoachTurn(**INTERACTIVE, **mode, learning_context=grant)


@pytest.mark.parametrize("mode", [{}, DEMO])
@pytest.mark.parametrize("field", ["selected_text", "chapter_excerpt"])
def test_private_page_material_remains_legacy_only(mode, field):
    page = {"problem_id": 146, field: "private excerpt"}
    CoachTurn(**BASE, **mode, presentation="teaching-v1", page_context=page)
    with pytest.raises(ValidationError):
        CoachTurn(**INTERACTIVE, **mode, page_context=page)


@pytest.mark.parametrize(
    "fields",
    [
        {"study_mode": "review"},
        {"study_mode": "code"},
        {"study_mode": "code", "practice_snapshot": "return 1"},
        {"practice_snapshot": "return 1"},
        {"study_mode": "hint"},
        {"study_mode": "hint", "teaching_step": "key"},
        {"study_mode": "auto", "teaching_step": "demo"},
        {"interactive_view": {"v": 1, "blocks": [{"type": "animation", "problem_id": 146}]}},
        {"blocks": []},
        {"interaction": {"step": 1}},
        {"url": "https://example.invalid"},
        {"tools": []},
        {"page_context": {"tool": "get_problem"}},
        {"page_context": {"title": "https://example.invalid"}},
        {"page_context": {"public_notes": "javascript:alert(1)"}},
    ],
)
def test_reject_incompatible_context_and_caller_supplied_controls(fields):
    with pytest.raises(ValidationError):
        CoachTurn(**INTERACTIVE, **fields)


def test_legacy_code_review_still_accepts_source():
    source = {"study_mode": "code", "practice_snapshot": "return 1"}
    assert CoachTurn(**BASE, presentation="code-v1", **source).evidence() == source
