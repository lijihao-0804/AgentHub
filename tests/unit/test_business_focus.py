"""Offline development checks for selection only. No question or rubric enters focus."""

import json
from pathlib import Path

import pytest

from packages.core.interview_focus import focus
from packages.core.project_material import parse_material


def _check(material: str, expected: str) -> None:
    sources = parse_material(material)
    selected = focus(sources)
    assert tuple(s.label for s in selected) == tuple(expected.split())
    assert all(any(s is original for original in sources) for s in selected)
    assert focus(sources) == selected


def test_published_development_briefs() -> None:
    path = Path(__file__).parents[2] / "docs/reviews/convergence-20261226/project-check.json"
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    expected = ["S1 S2 S3", "S1 S2", "S1 S2 S3", "S1 S2 S3", "S1 S2 S3", "S1 S2 S3"]
    for row, labels in zip(rows, expected, strict=True):
        _check(row["material"], labels)


def test_no_synthetic_personal_claim() -> None:
    assert focus(()) == ()
    _check("【S8】团队：代码：审核由异步任务执行。", "S8")


def test_unknown_answer_is_not_an_affirmation() -> None:
    _check("【S5】团队：计划开放临时报名。【S8】本人：还未确认。", "S5 S8")


def test_attribution_is_not_revoked_by_an_observation() -> None:
    _check(
        "【S1】本人：我负责账期核对。"
        "【S3】团队：账期核对未实现自动化。"
        "【S4】本人：我只看到一份账期核对记录。",
        "S1 S3 S4",
    )


@pytest.mark.parametrize("tail", ["", "【S2】本人：是的。"])
def test_role_retraction_survives_acknowledgement(tail: str) -> None:
    _check(
        "【S8】本人：我设置了缓存过期时间。"
        "【S10】本人：代码：缓存过期时间为两分钟。"
        "【S3】本人：更正，同事设置，本人仅验收。" + tail,
        "S3 S10",
    )


def test_retracted_claim_stays_out_after_more_evidence() -> None:
    _check(
        "【S1】本人：我设计了席位分配。"
        "【S7】本人：更正，我只验收。"
        "【S11】团队：代码：席位分配先检查余量。"
        "【S5】本人：已答，验收席位分配时模拟了两人抢最后一个席位。",
        "S5 S7 S11",
    )


def test_targeted_withdrawal_preserves_supporting_record() -> None:
    _check(
        "【S11】本人：我认为账期已缩短到一天。"
        "【S2】团队：代码：账期由外部配置决定。"
        "【S4】本人：撤回 S11，依据 S2 不能确认实际账期。",
        "S2 S4",
    )


def test_version_disagreement_is_not_retraction() -> None:
    _check(
        "【S19】团队：提交记录：配额按小时刷新。"
        "【S4】团队：代码：配额按天刷新。"
        "【S3】团队：代码：配色取自设备。"
        "【S12】本人：已核对配额刷新，线上频率仍不明。",
        "S4 S12 S19",
    )


def test_conflict_and_role_boundary_outrank_repeated_background() -> None:
    _check(
        "【S1】本人：我实现了缓存预热。"
        "【S8】团队：代码：缓存预热未启用。"
        "【S9】团队：缓存预热开关状态检查页面已添加。"
        "【S2】本人：更正，缓存预热由同事实现，我只验收。"
        "【S10】本人：刚才核对了缓存预热开关状态，显示已启用。",
        "S2 S8 S10",
    )


def test_follow_last_answer_and_scope_not_first_source() -> None:
    _check(
        "【S1】本人：甲项目我负责票据过期处理。"
        "【S2】团队：甲项目票据过期按自然日计算。"
        "【S3】团队：乙项目票据过期按小时计算。"
        "【S4】本人：乙项目我只核对票据过期边界。",
        "S3 S4",
    )


@pytest.mark.parametrize("target, expected", [("通知", "S1 S2 S3"), ("账单", "S1 S2")])
def test_same_key_cannot_prove_different_effect(target: str, expected: str) -> None:
    _check(
        "【S1】本人：我负责通知去重。"
        "【S2】团队：代码：通知按业务号判重，命中即返回。"
        f"【S3】本人：测试：同一业务号投递两次，断言{target}发送一次。",
        expected,
    )
