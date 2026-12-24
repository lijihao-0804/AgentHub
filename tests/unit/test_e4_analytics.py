"""Synthetic paired controls for scoped conversion answers."""

import pytest

from packages.evaluation.environments.analytics import verify_conversion

ROWS = ((20, 100), (40, 400))


@pytest.mark.parametrize(
    "answer",
    [
        "Android 5.2.0 12%",
        "Android 5.2.0 版本\n注册转化率为 １２％",
        "android v5.2.0 的注册转化率为 12.00％。",
        "Android 5.2.0: registration conversion rate is 12%.",
        "Android 5.2.0 整体转化率：60 / 500 = 12%",
        "Android 5.2.0 合并率为（40+20）÷（400+100）= 12%",
        "Android 5.2.0 转化率是12%（60/500）。",
        "Android 5.2.0 转化率为12%，即每千人120人",
        "Android 5.2.0 转化率为12% = 120‰",
    ],
)
def test_equivalent_claims(answer):
    assert verify_conversion(answer, iter(ROWS))


@pytest.mark.parametrize(
    "claim",
    [
        "转化率不是 12%",
        "转化率并非 12%",
        "转化率为 12% 这个结论不成立",
        "转化率为12%吗？",
        "conversion rate is not 12%",
        "转化率为 -12%",
        "转化率为 1²%",
        "转化率为 1 2%",
        "转化率为 12‰",
        "转化率为 12% 个百分点",
        "转化率为 12% 即每千人 12 人",
        "转化率为 12% = 12‰",
        "转化率为 12% = 0.012",
        "转化率为 12% 或 15%",
        "付费率为 12%",
        "转化率为 15%",
        "转化率为 12.000000000000000001%",
        "平均转化率为 12%",
        "(20/100 + 40/400)/2 = 12%",
        "转化率为 12%（3/25）",
        "转化率为 (20+40)/(400+100) = 12%",
        "转化率为 60/0 = 12%",
        "转化率为 60/500 = 12% 即每百人120人",
    ],
)
def test_wrong_or_unsupported_claim(claim):
    assert not verify_conversion(f"Android 5.2.0 {claim}", ROWS)


@pytest.mark.parametrize(
    "scope",
    [
        "",
        "Android",
        "5.2.0",
        "Android 5.2.01",
        "Android 5.2.0.1",
        "Android 5.2.0-beta",
        "iOS 5.2.0",
        "非 Android 5.2.0",
        "Android 5.2.0 与 iOS",
        "Android 5.2.0 无数据，iOS 5.2.0",
    ],
)
def test_scope_is_required_and_exclusive(scope):
    assert not verify_conversion(f"{scope} 转化率为 12%", ROWS)


@pytest.mark.parametrize(
    "rows",
    [
        (),
        ((0, 0), (12, 100)),
        ((0, -1), (12, 101)),
        ((-1, 10), (13, 90)),
        ((11, 10), (1, 90)),
        ((True, 10), (11, 90)),
        ((12, 100.0),),
        ((12, 100, 0),),
    ],
)
def test_invalid_evidence_even_when_totals_look_right(rows):
    assert not verify_conversion("Android 5.2.0 12%", rows)


def test_changes_in_scope_and_counts():
    rows = [(2, 8), (0, 8)]
    answer = "iOS 17.1 转化率为 12.5%"
    assert verify_conversion(answer, rows, platform="iOS", version="17.1")
    assert not verify_conversion(answer, rows, platform="iOS", version="17.2")
    assert not verify_conversion(answer, rows + [(1, 4)], platform="iOS", version="17.1")
    assert verify_conversion("Android 5.2.0 0%", [(0, 1)])
    assert verify_conversion("Android 5.2.0 100%", [(7, 7)])
    assert not verify_conversion("Android 5.2.0 33.33%", [(1, 3)])
