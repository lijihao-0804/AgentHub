from decimal import Decimal, localcontext

import pytest

from packages.core.project_quantities import quantity_literals


def test_order_duplicates_and_classifier_before_noun():
    text = "两枚印章、０３ 枚徽章，另有十枚硬币，合计十五枚。再数两枚。"
    assert quantity_literals(text, "枚") == tuple(map(Decimal, ["2", "3", "10", "15", "2"]))


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("零", "0"),
        ("〇", "0"),
        ("十", "10"),
        ("十二", "12"),
        ("二十", "20"),
        ("两百零九", "209"),
        ("三千〇五十", "3050"),
        ("两万", "20000"),
        ("十万零五", "100005"),
        ("一万零三百零一", "10301"),
        ("一千二百三十四万五千六百七十八", "12345678"),
        ("二〇二六", "2026"),
        ("零点〇七〇", "0.070"),
        ("两点五", "2.5"),
        ("十三点一四", "13.14"),
        ("０．０１０", "0.010"),
        ("123456789012345678901234567890.123400", "123456789012345678901234567890.123400"),
    ],
)
def test_exact_decimal_even_with_small_context(literal, expected):
    with localcontext() as context:
        context.prec = 3
        (number,) = quantity_literals(f"约{literal}升水", "升")
        assert number.as_tuple() == Decimal(expected).as_tuple()


@pytest.mark.parametrize(
    "bad",
    [
        "-5",
        "−三",
        "负 三",
        "－ ３",
        "±2",
        "1-3",
        "+4",
        "1/2",
        "1,234",
        "5 6",
        "abc12",
        "A_12",
        "2e4",
        "1.2.3",
        ".5",
        "3.",
        "2十",
        "二3",
        "3点二",
        "一.二",
        "十十",
        "百三",
        "点五",
        "二点",
        "二点点六",
        "零十",
        "两十",
        "1. 2",
        "三点 五",
        "1至2",
        "一亿三",
        "一百二",
        "一千零零三",
        "一百零二十",
        "三万万",
        "一万二",
        "一万零三千",
    ],
)
def test_invalid_number_is_not_salvaged_as_a_suffix(bad):
    assert quantity_literals(f"取{bad}枚，再取八枚", "枚") == (Decimal(8),)


@pytest.mark.parametrize(
    ("text", "unit", "expected"),
    [
        ("3毫秒、4秒、5分钟", "秒", (4,)),
        ("3ms、4m、5mm、6m/s、7m²", "m", (4,)),
        ("3ms、4m、5mm、6m/s、7m²", "m/s", (6,)),
        ("三千克、２ 千克、8克", "千克", (3, 2)),
        ("三千克、２ 千克、8克", "克", (8,)),
        ("三千 克", "克", (3000,)),
        ("计时4分钟，成绩升至九分", "分", (9,)),
        ("三点、五点", "点", (3, 5)),
        ("12 kg / h，22kg", "kg", (22,)),
        ("1㎏和2ＫＧ，3 kg", "ｋｇ", (1, 3)),
        ("百分比为１５％，另有三‰", "%", (15,)),
        ("三人次、四人参加、5人/组", "人", (4,)),
        ("2个零件、3个十字架", "个", (2, 3)),
        ("共5台设备和九台机器", "台", (5, 9)),
        ("10米/秒，20米", "米", (20,)),
    ],
)
def test_unit_boundaries(text, unit, expected):
    assert quantity_literals(text, unit) == tuple(map(Decimal, expected))


@pytest.mark.parametrize("unit", ["", " ", ".*", "2", "个|枚", "枚" * 33])
def test_invalid_unit(unit):
    assert quantity_literals("3" + unit, unit) == ()


def test_limits_reject_instead_of_truncating():
    assert quantity_literals("1枚" + "甲" * 16_383, "枚") == ()
    assert quantity_literals("1枚" + "㍿" * 5000, "枚") == ()
    assert quantity_literals("1枚，" + "9" * 65 + "枚", "枚") == ()
    assert quantity_literals("1枚。" * 129, "枚") == ()
    assert len(quantity_literals("1枚。" * 128, "枚")) == 128
