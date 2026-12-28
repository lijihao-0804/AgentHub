"""A repeated report frame cannot override a scope, grant or version conflict."""

import pytest

from scripts.night_oral import evaluate


def document(header, frame):
    return (
        f"【S1】团队：{header}目标：到场人数至少50人，签到人数至少30人。"
        f"【S2】团队：{frame}最终实测到场人数60人，签到人数40人。"
    )


@pytest.mark.parametrize(
    "scope", ["东区", "南场", "首场", "周一", "线下", "北院", "第四场", "星期三"]
)
def test_fully_repeated_scope_in_order(scope):
    text = document(scope, scope)
    r = evaluate(text, "I")
    assert r["status"] == ["Y", "Y"] and r["dispatch"] is False
    assert [p["label"] for p in r["selected"]] == ["S2", "S2"]
    assert evaluate(text, "I", authorized=False) == {"entered": False, "reason": "revoked"}
    assert evaluate(text, "I", expected_snapshot="0" * 64) == {
        "entered": False,
        "reason": "snapshot_changed",
    }


@pytest.mark.parametrize(
    "first,second", [("东区", "西区"), ("周五", "周一"), ("第二场", "首场"), ("线上", "线下")]
)
def test_other_scope_cannot_approve(first, second):
    answer = evaluate(document(first, second), "I", "1,2")
    assert answer.get("status") == ["U", "U"] or (
        answer.get("status") is None
        and answer.get("reason") in {"unverified_link", "stage", "unavailable"}
    )


def test_disclaimer_not_lost_by_matching_scope():
    raw = document("东区", "东区")
    for suffix in ("这不是本次的结果。", "别把这份材料给模型。", "记录尚未复核。"):
        answer = evaluate(raw + suffix, "I", "1,2")
        assert answer.get("status") == ["U", "U"] or (
            answer.get("status") is None
            and answer.get("reason") in {"unverified_link", "stage", "unavailable"}
        )
