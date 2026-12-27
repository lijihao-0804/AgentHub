from decimal import Decimal, localcontext

import pytest

from packages.core.project_spans import QuantitySpan, spans


def test_source_offsets_duplicates_and_scales():
    text = "🧭三千米、4 米、三千 毫米、0.2公里、4米"
    expected = [("三千米", 3000), ("4 米", 4), ("三千 毫米", 3), ("0.2公里", 200), ("4米", 4)]
    found = spans(text, "米")
    assert found[0] == QuantitySpan(1, 4, Decimal(3000))
    assert [(text[s.start : s.end], s.value) for s in found] == expected
    assert all(isinstance(s.value, Decimal) for s in found)


@pytest.mark.parametrize(
    ("text", "unit", "expected"),
    [
        ("达百分之九十九点〇五、99.05%、百分之 99.05", "%", ["99.05"] * 3),
        ("共三千克、500 克、二公斤", "克", ["3000", "500", "2000"]),
        ("三枚印章、两万零三枚、十枚", "枚", ["3", "20003", "10"]),
        ("统计三人次、两人参加", "人", ["2"]),
        ("一小时、1秒、30秒、60000毫秒", "分钟", ["60", "0.5", "1"]),
        ("3ms、4m、5mm、6m/s、7m2", "m", ["4"]),
        ("完成率从百分之三十提升至40%", "%", ["30", "40"]),
        ("三点、五点", "点", ["3", "5"]),
    ],
)
def test_values(text, unit, expected):
    assert [s.value for s in spans(text, unit)] == list(map(Decimal, expected))


def test_percent_includes_prefix_and_spaces():
    text = "值为百分之 三点五、3.5 %"
    assert [text[s.start : s.end] for s in spans(text, "%")] == ["百分之 三点五", "3.5 %"]


@pytest.mark.parametrize(
    "bad",
    [
        "-2",
        "负 两",
        "1 到 3",
        "二至三",
        "3秒到4",
        "一秒至两",
        "2秒—3",
        "1,234",
        "二3",
        "二点",
        "三点 五",
        "1 2",
        "2e5",
        ".5",
        "1.2.3",
        "12/3",
        "1亿三",
        "±5",
        "百分之十",
        "3小时20分钟5",
        "2分钟半又负3",
        "十十",
        "2×4",
        "1分钟 4",
    ],
)
def test_bad_number_not_rescued(bad):
    text = f"取{bad}秒,另取八秒"
    assert spans(text, "秒") == (QuantitySpan(len(text) - 2, len(text), Decimal(8)),)


@pytest.mark.parametrize(
    ("text", "unit"),
    [
        ("1米/秒", "米"),
        ("3人 到 5人", "人"),
        ("2人 次", "人"),
        ("3秒钟", "秒"),
        ("百分之三亿", "%"),
        ("三秒厘米", "秒"),
        ("2米 · 秒", "米"),
        ("3米每秒", "米"),
        ("3米^2", "米"),
        ("3米2", "米"),
        ("三小时半", "小时"),
        ("三千瓦", "瓦"),
        ("3人天", "人"),
        ("百分之五个百分点", "%"),
        ("百分之三秒", "%"),
        ("百分之三%", "%"),
        ("百分之三至百分之五", "%"),
        ("3%到5%", "%"),
        ("3至5%", "%"),
        ("负百分之二", "%"),
        ("百分之负二", "%"),
        ("三‰", "%"),
        ("3秒", "米"),
        ("2毫升", "克"),
        ("1秒", "分钟"),
        ("3秒", ".*"),
        ("3秒", ""),
    ],
)
def test_no_partial_matches(text, unit):
    assert not spans(text, unit)


def test_exact_conversion_and_limits():
    with localcontext() as ctx:
        ctx.prec = 2
        assert spans("123.456升", "毫升")[0].value == Decimal("123456")
        assert not spans("1秒", "分钟")
    assert spans("字" * 418 + "1秒", "秒")
    assert not spans("字" * 419 + "1秒", "秒")
    assert not spans("1秒," + "9" * 65 + "秒", "秒")
    assert not spans("1秒," * 129, "秒")
