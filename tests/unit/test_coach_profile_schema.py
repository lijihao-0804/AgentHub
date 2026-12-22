"""Wire contract only. Scheduling, fact collection and signing belong to the site."""

import json

import pytest
from pydantic import ValidationError

from apps.api.coach_learning import PROFILE_TOPICS, LearningFacts, LearningProfile

MAX = 100_000_000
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
COUNTS = (
    "submits",
    "ac_submits",
    "previous_submits",
    "previous_ac_submits",
    "independent",
    "assisted",
    "due",
    "topic_submits",
    "topic_ac_submits",
)
EMPTY = {
    "date": "2024-02-29",
    "days": 1,
    "goal": 0,
    "minutes": 0,
    **dict.fromkeys(COUNTS, 0),
    "topic": "none",
    "error": "none",
    "reason": "none",
}


def roundtrip(profile):
    wire = {"profile": profile}
    facts = LearningFacts.model_validate_json(json.dumps(wire, ensure_ascii=False))
    assert isinstance(facts.profile, LearningProfile)
    assert facts.model_dump(mode="json", exclude_none=True) == wire
    assert facts.progress is facts.queue is None


@pytest.mark.parametrize(
    "profile",
    [
        PROFILE,
        EMPTY,
        EMPTY | {"independent": 4, "assisted": 7, "error": "logic"},
        EMPTY | {"reason": "practice", "problem_id": 1},
        EMPTY | {"reason": "due", "problem_id": 3, "due": 1},
        PROFILE | {"reason": "weak", "due": 0, "topic_submits": 1, "topic_ac_submits": 0},
        PROFILE | {"topic": "none", "topic_submits": 0, "topic_ac_submits": 0},
        PROFILE
        | dict.fromkeys(COUNTS, MAX)
        | {"days": 30, "goal": 100_000, "minutes": 1_440, "problem_id": MAX},
    ],
)
def test_profiles_roundtrip_without_derived_or_defaulted_facts(profile):
    roundtrip(profile)


def test_exact_public_topics_and_errors():
    topics = (
        "AI算子与Agent手撕 二分查找 二叉树 动态规划 双指针 哈希表 回溯 图论 堆 多维动态规划 "
        "子串 并发与工程手撕 技巧 普通数组 栈 滑动窗口 矩阵 贪心 链表"
    ).split()
    assert len(PROFILE_TOPICS) == len(set(PROFILE_TOPICS)) == 19
    assert set(PROFILE_TOPICS) == set(topics)
    for topic in topics:
        roundtrip(PROFILE | {"topic": topic})
    for error in ("none", "boundary", "logic", "implementation", "complexity", "syntax"):
        roundtrip(PROFILE | {"error": error})


@pytest.mark.parametrize("name", PROFILE)
def test_missing_field_or_explicit_null_is_rejected(name):
    missing = PROFILE.copy()
    del missing[name]
    for value in (missing, PROFILE | {name: None}):
        with pytest.raises(ValidationError):
            LearningProfile.model_validate(value)


@pytest.mark.parametrize("name", ["days", "minutes", "goal", "problem_id", *COUNTS])
def test_numeric_fields_are_strict_for_python_and_json(name):
    for value in (True, False, str(PROFILE[name]), float(PROFILE[name]), -1, MAX + 1):
        data = PROFILE | {name: value}
        with pytest.raises(ValidationError):
            LearningProfile.model_validate(data)
        with pytest.raises(ValidationError):
            LearningProfile.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    "change",
    [
        {"date": "2026-02-29"},
        {"date": "20261222"},
        {"date": "2026-W52-2"},
        {"date": "2026-12-22T00:00:00Z"},
        {"date": "２０２６-１２-２２"},
        {"days": 1.0},
        {"days": 14},
        {"goal": 100_001},
        {"minutes": 1_441},
        {"problem_id": 0},
        {"topic": "数组"},
        {"topic": "链表 "},
        {"topic": "NONE"},
        {"error": "timeout"},
        {"reason": "review"},
        {"reason": "none"},
        {"due": 0},
        {"ac_submits": 10},
        {"previous_ac_submits": 7},
        {"topic": "none"},
        {"topic": "none", "topic_submits": 0, "topic_ac_submits": 1},
        {"topic_submits": 0, "topic_ac_submits": 0},
        {"topic_submits": 10},
        {"topic_ac_submits": 5},
        {"topic_submits": 5, "topic_ac_submits": 5},
        {"topic_submits": 4, "topic_ac_submits": 1, "ac_submits": 7},
        {"reason": "weak", "topic_ac_submits": 4},
        {"reason": "weak", "topic": "none", "topic_submits": 0, "topic_ac_submits": 0},
        {"mastery": 0.8},
        {"review_interval": 6},
        {"user_id": "private"},
        {"note": "private"},
    ],
)
def test_invalid_profile_values_combinations_and_unknown_fields(change):
    with pytest.raises(ValidationError):
        LearningFacts.model_validate({"profile": PROFILE | change})


def test_recommendation_requires_exactly_one_problem_and_reason_pair():
    for reason in ("due", "weak", "practice"):
        data = PROFILE | {"reason": reason}
        del data["problem_id"]
        with pytest.raises(ValidationError):
            LearningProfile.model_validate(data)
    with pytest.raises(ValidationError):
        LearningProfile.model_validate(EMPTY | {"problem_id": None})


def test_profile_is_exclusive_and_legacy_facts_still_roundtrip():
    progress = {"problem_id": 206, "rounds": 1, "submits": 2, "ac_submits": 1}
    queue = {"date": PROFILE["date"], "overdue": 1, "due_today": 0, "problem_ids": [206]}
    legacy = {"progress": progress, "queue": queue}
    for old in (legacy, {"progress": progress}, {"queue": queue}):
        assert LearningFacts.model_validate(old).model_dump(exclude_none=True) == old
        for profile in (PROFILE, None):
            with pytest.raises(ValidationError):
                LearningFacts.model_validate(old | {"profile": profile})
    for extra in ({"queue": None}, {"progress": None}, {"private": "unexpected"}):
        with pytest.raises(ValidationError):
            LearningFacts.model_validate({"profile": PROFILE, **extra})
