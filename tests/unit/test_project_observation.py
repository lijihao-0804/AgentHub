import pytest

from packages.core.project_observation import match_observation


@pytest.mark.parametrize(
    ("subject", "field", "amount", "unit"),
    [
        ("档案迁移", "原页数", 38, "张"),
        ("配餐分发", "发放量", 61, "份"),
        ("质检复盘", "返修量", 8, "件"),
        ("库存盘点", "可用箱数", 89, "个"),
        ("航站分拣", "进站量", 81, "件"),
        ("场馆入场", "到场数", 62, "人"),
    ],
)
def test_close30_development_pairs(subject, field, amount, unit):
    for link in ("", "的", "这次统计的", "本次记录的", "实际测得的"):
        text = f"{subject}{link}{field}为{amount}{unit}。"
        assert match_observation(text, subject, field, f"{amount}{unit}") is True
        assert match_observation(text, subject, field, f"{amount - 1}{unit}") is False
        assert match_observation(text, subject, field, str(amount)) is None


@pytest.mark.parametrize(
    "text",
    [
        "本次测得泵站A的温差为-2.50 °C。",
        "这次统计，泵站A的温差为-2.5°C。",
        "本次记录的泵站A温差是-2.5°C",
        "泵站A温差实测为 -2.5°C",
        "泵站A 的 温差：-2.5°C",
        "泵站A温差统计结果是-2.5°C",
    ],
)
def test_decimal_and_reporting_phrases(text):
    assert match_observation(text, "泵站A", "温差", "-2.5°C") is True
    assert match_observation(text, "泵站A", "温差", "2.5°C") is False


@pytest.mark.parametrize(
    "text",
    [
        "北航站分拣进站量为81件",
        "航站分拣监控的进站量为81件",
        "航站分拣的旁路进站量为81件",
        "航站分拣这次统计的进站量上限为81件",
        "航站分拣这次统计的转运量为81件",
        "航站分拣上批统计的进站量为81件",
        "第二批，航站分拣进站量为81件",
        "昨日，航站分拣进站量为81件",
        "航站分拣12月3日的进站量为81件",
        "航站分拣进站量为81件（第二批）",
        "航站分拣由同事负责的进站量为81件",
        "我负责航站分拣进站量为81件",
        "航站分拣进站量为81件，非本人负责",
        "航站分拣进站量为81箱",
        "航站分拣进站量为80件/天",
        "航站分拣进站量为81",
        "航站分拣进站量为约81件",
        "航站分拣进站量为80至81件",
        "航站分拣进站量为81件左右",
        "航站分拣进站量为81件，待确认",
        "航站分拣进站量为81件。尚未核实。",
        "航站分拣进站量预计为81件",
        "航站分拣进站量不是81件",
        "航站分拣进站量为81件，后更正为80件",
        "航站分拣进站量为81件。航站分拣进站量为81件。",
        "航站分拣进站量为81件，转运量为54件",
        "进站量为81件",
    ],
)
def test_unbound_observation_is_neither_match_nor_discrepancy(text):
    for claim in ("81件", "82件"):
        assert match_observation(text, "航站分拣", "进站量", claim) is None


def test_literal_names_and_exact_precision():
    text = "A+B的P(99)为9007199254740993ms"
    assert match_observation(text, "A+B", "P(99)", "9007199254740992ms") is False
    assert match_observation(text, "A+B", "P(99)", "9007199254740993秒") is None
    assert match_observation(text, "A.B", "P(99)", "9007199254740993ms") is None
    assert match_observation("工序缺陷率为0%", "工序", "缺陷率", "0%") is True
    assert match_observation("工序缺陷数为0", "工序", "缺陷数", "0") is True
    assert match_observation("工序缺陷数为未知", "工序", "缺陷数", "未知") is None


@pytest.mark.parametrize(
    "value", ["3件待核实", "3件左右", "3至5件", "3件或4件", "3件以上", "3件暂定", "3kg暂定"]
)
def test_uncertain_claim_cannot_attest_itself(value):
    assert match_observation(f"工序缺陷数为{value}", "工序", "缺陷数", value) is None


@pytest.mark.parametrize(
    "template",
    [
        "按本次记录，{s}的{f}呢，实测是{v}。",
        "{v}，是{s}这次测得的{f}。",
        "本次记录显示，{s}，{f}为{v}。",
        "{f}这一项，{s}实测为{v}。",
        "{s}的{f}为{v}。这是本次实测结果。",
        "关于{s}，根据这次的测量记录，{f}是{v}。",
        "这是本次统计记录。{s}的{f}，经核对，为{v}。",
        "这次统计，{v}是{s}的{f}。",
    ],
)
@pytest.mark.parametrize(
    ("subject", "field", "unit"), [("甲区", "净重", "kg"), ("出口B2", "P95", "ms")]
)
def test_order_changes_do_not_relax_the_binding(template, subject, field, unit):
    def render(s=subject, f=field, v="4" + unit):
        return template.format(s=s, f=f, v=v)

    for claim, equal in (("4" + unit, True), ("5" + unit, False)):
        assert match_observation(render(), subject, field, claim) is equal
        for text in (
            render(s=subject + "旁路"),
            render(s="代管的" + subject),
            render(f="另一组的" + field),
            render(f=field + "目标值"),
            render(v="4" + unit + "/次"),
            render(v="4"),
            render(v="4" + unit + "到5" + unit),
            render(v="约4" + unit),
            "上个批次，" + render(),
            "截至周五，" + render(),
            "据另一组转述，" + render(),
            render() + "不含外包部分。",
            render() + "还没定。",
        ):
            assert match_observation(text, subject, field, claim) is None, text


@pytest.mark.parametrize(
    "text",
    [
        "甲区，按上次记录，净重是4kg。",
        "甲区的净重，按每小时计，是4kg。",
        "甲区的净重，换成乙区后，是4kg。",
        "甲区的净重，按同事的记录，是4kg。",
        "4kg是乙区的净重。甲区也一样。",
        "净重这一项，甲区和乙区合计为4kg。",
        "甲区的净重是4kg。以上是预估结果。",
        "这是本次实测结果。甲区净重是4kg。另有2kg。",
        "这是本次实测结果。甲区净重是4kg。由同事负责。",
        "甲区净重是4kg\x03",
        "记录甲区净重为4kg",
        "统计甲区净重为4kg",
        "甲区，的净重是4kg",
        "这是统计结果。甲区净重是4kg。以上是实测记录",
        "4kg这是甲区净重",
    ],
)
def test_report_must_not_discard_scope_or_change_speaker(text):
    assert match_observation(text, "甲区", "净重", "4kg") is None
