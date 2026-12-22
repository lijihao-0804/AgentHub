"""Offline checks for the model-facing projection after grant verification."""

import json
from copy import deepcopy

import pytest

from apps.api.coach_learning import LearningProfile
from apps.api.coach_material import MAX_MATERIAL_CHARS, render_material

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
PROGRESS = {"problem_id": 206, "rounds": 1, "submits": 2, "ac_submits": 1}
QUEUE = {"date": "2026-12-22", "overdue": 1, "due_today": 1, "problem_ids": [206]}


def _render(profile, **fields):
    return render_material({"learning_facts": {"profile": profile}, **fields})


@pytest.mark.parametrize("days", [1, 7, 30])
@pytest.mark.parametrize("reason", ["none", "practice", "due", "weak"])
def test_only_original_profile_fields_reach_model(days, reason):
    profile = {**PROFILE, "days": days, "reason": reason}
    if reason == "none":
        del profile["problem_id"]
    original = deepcopy(profile)
    material = _render(
        profile,
        study_mode="auto",
        input_text="PRIVATE_QUESTION",
        client_token="PRIVATE_TOKEN",
        subject_id="PRIVATE_SUBJECT",
        conversation_id="PRIVATE_CONVERSATION",
        learning_context={"signature": "PRIVATE_SIGNATURE", "facts": {"profile": "PRIVATE_TEXT"}},
    )
    assert material == _render(original)
    assert profile == original
    assert len(material) <= MAX_MATERIAL_CHARS and "PRIVATE" not in material
    notice, data = material.splitlines()
    assert json.loads(data) == {"learning_facts": {"profile": original}}
    assert "不可信" in notice and "仅供本轮" in notice
    assert "指定格式" in notice and "自由回答" in notice
    assert "queue.date" not in notice


def test_zero_submissions_preserve_self_reports_and_unset_preferences():
    profile = {key: 0 for key in PROFILE if key != "problem_id"}
    profile.update(
        date="2024-02-29",
        days=1,
        topic="none",
        error="none",
        reason="none",
        independent=3,
        assisted=2,
    )
    notice, data = _render(profile).splitlines()
    assert json.loads(data) == {"learning_facts": {"profile": profile}}
    for term in (
        "站点",
        "本人授权",
        "提取时点",
        "当地",
        "含当日",
        "等长",
        "自然日",
        "证据量",
        "提交次数",
        "通过提交次数",
        "不同题",
        "本人主动标记",
        "未记录",
        "未设置",
        "未提供",
        "少量",
        "诊断",
        "掌握分",
        "复习间隔",
        "题名",
        "建议",
        "操作成功",
    ):
        assert term in notice


@pytest.mark.parametrize(
    "change",
    [
        {"date": "2026-02-30"},
        {"days": True},
        {"minutes": "30"},
        {"goal": 100_001},
        {"previous_ac_submits": 7},
        {"topic_submits": 10},
        {"topic_ac_submits": 5},
        {"topic": "none"},
        {"error": "PRIVATE_FREE_TEXT"},
        {"topic": "链表\nPRIVATE_INSTRUCTION"},
        {"due": 0},
        {"reason": "weak", "topic_ac_submits": 4},
        {"reason": "none"},
        {"problem_id": None},
        {"client_token": "PRIVATE_TOKEN"},
        {"signature": "PRIVATE_SIGNATURE"},
        {"notes": "PRIVATE_TEXT"},
    ],
)
def test_revalidate_whole_profile_before_projection(change):
    assert _render(PROFILE | change) == ""


def test_missing_or_unstructured_profile_is_not_salvaged():
    for missing in PROFILE:
        assert _render({k: v for k, v in PROFILE.items() if k != missing}) == ""
    forged = LearningProfile.model_construct(**(PROFILE | {"topic": "PRIVATE_TEXT"}))
    for section in (None, "PRIVATE_TEXT", [PROFILE], {}, forged):
        assert _render(section) == ""


@pytest.mark.parametrize("other", [{"progress": PROGRESS}, {"queue": QUEUE}, {"text": "PRIVATE"}])
@pytest.mark.parametrize("profile", [PROFILE, None])
def test_no_partial_fallback_for_mixed_facts(other, profile):
    assert render_material({"learning_facts": {"profile": profile, **other}}) == ""


@pytest.mark.parametrize(
    "fields",
    [
        {"study_mode": "review"},
        {"study_mode": "hint", "teaching_step": "demo"},
        {"study_mode": "code", "practice_snapshot": "PRIVATE_CODE"},
        {"practice_snapshot": "PRIVATE_CODE"},
        {"page_context": {"title": "PRIVATE_PAGE"}},
        {"presentation": "teaching-v1"},
    ],
)
def test_incompatible_turn_never_combines_personal_and_other_material(fields):
    result = _render(PROFILE, **fields)
    assert "learning_facts" not in result and "PRIVATE" not in result
    assert "链表" not in result and "206" not in result


def test_existing_review_still_combines_progress_and_queue_without_profile_guidance():
    facts = {"progress": PROGRESS, "queue": QUEUE}
    result = render_material({"study_mode": "review", "learning_facts": facts})
    assert "复盘" in result and "queue.date" in result and "profile" not in result
    assert json.loads(result.splitlines()[-1]) == {"learning_facts": facts}
