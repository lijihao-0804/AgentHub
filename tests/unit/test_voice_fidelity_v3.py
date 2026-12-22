import json

import pytest

from packages.evaluation.voice_transcription import (
    FIDELITY_VERSION,
    VERSION,
    score_fidelity_v3,
    score_transcript,
)


@pytest.mark.parametrize(
    ("reference", "actual"),
    [
        ("十进制", "10进制"),
        ("三零四响应不带正文", "304响应不带正文"),
        ("状态码三百零四", "状态码３０４"),
        ("两千零二十四次", "2024次"),
        ("负零点零五秒", "−0.05s"),
        ("百分之负三点五", "-3.5 %"),
        ("百分之九十九点九", "99.9%"),
        ("正十二毫秒", "+12ms"),
        ("〇〇七", "007"),
        ("零点五", ".5"),
    ],
)
def test_notation_is_a_sidecar_not_a_rescore(reference, actual):
    old = score_transcript(reference, actual)
    assert old["version"] == VERSION == "voice-transcription-v1"
    assert old["number_changed"] and old["cer"] > 0
    for pair in ((reference, actual), (actual, reference)):
        result = score_fidelity_v3(*pair)
        assert result["version"] == FIDELITY_VERSION == "voice-fidelity-v3.1"
        assert result["number_notation_only"] is True
        assert result["number_value_changed"] is False
        assert result["number_matches"] == result["number_notation_changes"] == 1
        assert result["number_unresolved"] == 0
    assert score_transcript(reference, actual) == old
    assert "number_value_changed" not in old


@pytest.mark.parametrize(
    ("reference", "actual"),
    [
        ("三，零四", "304"),
        ("一 五", "一五"),
        ("1 5", "15"),
        ("-3", "3"),
        ("- 3", "3"),
        ("负 三", "3"),
        ("正三", "负三"),
        ("百分之十", "10"),
        ("三点零五", "3.5"),
        ("零点一零", "0.1"),
        (".5", "5"),
        ("一零零", "10"),
        ("零零七", "7"),
        ("先二后四", "先4后2"),
        ("三次再三次", "3次"),
        ("允许", "允许1次"),
        ("三十", "十三"),
        ("v1.2.3", "v1.23"),
        ("三零四", "三零五"),
    ],
)
def test_value_alerts(reference, actual):
    for pair in ((reference, actual), (actual, reference)):
        result = score_fidelity_v3(*pair)
        assert result["number_value_changed"] is True
        assert result["number_notation_only"] is False


@pytest.mark.parametrize(
    ("reference", "actual"),
    [("不超过十次", "不少于10次"), ("<=3", "<3"), ("≥三", "3"), ("大于等于十", "等于10")],
)
def test_comparison_boundary(reference, actual):
    result = score_fidelity_v3(reference, actual)
    assert result["bound_changed"] is True
    assert result["number_notation_only"] is result["number_value_changed"] is False


def test_mixed_changes_and_unit():
    result = score_fidelity_v3("等待十秒再试两次", "等待10秒再试3次")
    assert result["number_notation_changes"] == 1
    assert result["number_value_changed"] and not result["number_notation_only"]
    result = score_fidelity_v3("等待十毫秒", "等待10秒")
    assert result["unit_changed"] is True
    assert result["number_notation_only"] is result["number_value_changed"] is False


@pytest.mark.parametrize("ambiguous", ["一百二", "一千三", "一万二", "十十", "三百四五"])
def test_no_guessing(ambiguous):
    result = score_fidelity_v3(ambiguous, "120")
    assert result["number_unresolved"] == 1
    assert result["number_value_changed"] is result["number_notation_only"] is None


@pytest.mark.parametrize(
    ("spoken", "written", "count"),
    [
        ("五分之二乘三分之一", "2/5乘1/3", 2),
        ("负七分之四乘以九分之二", "−4/7 × 2/9", 2),
        ("十一分之负六", "-6/11", 1),
        ("每次三十二位", "32位/次", 1),
        ("每秒八字节", "8字节/s", 1),
        ("每次十六位每次八位", "16位/次 8位/次", 2),
        ("三万", "30,000", 1),
        ("一万零三十次", "10,030次", 1),
        ("一百二十三万四千五百六十七", "1,234,567", 1),
        ("负二千零九点五秒", "-2,009.5s", 1),
        ("四乘以三千等于一万二千", "4×3,000=12,000", 3),
        ("七乘负八", "7 * -8", 2),
    ],
)
def test_ordered_operands_and_rates(spoken, written, count):
    for pair in ((spoken, written), (written, spoken)):
        result = score_fidelity_v3(*pair)
        assert result["number_matches"] == count
        assert result["number_notation_only"] is True
        assert result["number_unresolved"] == 0
        assert result["number_value_changed"] is False


@pytest.mark.parametrize(
    ("spoken", "written"),
    [
        ("七分之三", "7/3"),
        ("负七分之三", "3/7"),
        ("七分之三", "3/-7"),
        ("四分之二", "1/2"),
        ("七分之三乘五分之二", "2/5×3/7"),
        ("三乘四", "4×3"),
        ("三乘四", "3÷4"),
        ("三乘负四", "3×4"),
        ("二千零五", "2,050"),
        ("每次负十六位", "16位/次"),
        ("一千二再负四", "1200再4"),
        ("负一千二", "1200"),
    ],
)
def test_changed_operand_is_not_notation(spoken, written):
    for pair in ((spoken, written), (written, spoken)):
        result = score_fidelity_v3(*pair)
        assert result["number_value_changed"] is True
        assert result["number_notation_only"] is False


@pytest.mark.parametrize("written", ["16位/秒", "16字节/次", "16位", "16/次"])
def test_rate_unit_changed(written):
    result = score_fidelity_v3("每次十六位", written)
    assert result["unit_changed"] is True
    assert result["number_notation_only"] is False


@pytest.mark.parametrize("value", ["3/0", "零分之三", "1,23,456", "万", "一万零"])
def test_unsupported_operands_abstain(value):
    result = score_fidelity_v3(value, "123456")
    assert result["number_unresolved"] > 0
    assert result["number_value_changed"] is result["number_notation_only"] is None


@pytest.mark.parametrize(
    ("reference", "actual"),
    [
        ("不重试三次", "重试3次"),
        ("不能不提交", "不能提交"),
        ("先不读再写", "先读再不写"),
        ("没有提交", "有提交"),
        ("未提交", "提交"),
        ("有界队列", "无界队列"),
        ("do not retry", "do retry"),
        ("don't retry", "do retry"),
        ("no", "no2"),
    ],
)
def test_negation_occurrence_and_boundary(reference, actual):
    assert score_fidelity_v3(reference, actual)["negation_changed"] is True
    assert score_fidelity_v3(actual, reference)["negation_changed"] is True


def test_no_lexical_evidence():
    text = "未来是否非常一致，统一唯一索引和二叉树 not_ready notebook"
    result = score_fidelity_v3(text, text)
    assert result["available"]
    assert result["number_reference"] == result["negation_reference"] == 0
    assert result["number_value_changed"] is result["negation_changed"] is None
    assert score_fidelity_v3("不超过三次", "不超过3次")["negation_changed"] is False


@pytest.mark.parametrize(
    "missing",
    [
        None,
        4,
        "",
        "。？！",
        pytest.param("甲" * 2049, id="long"),
        pytest.param("千" * 8200, id="raw"),
    ],
)
def test_unavailable(missing):
    for pair in ((missing, "甲"), ("甲", missing)):
        result = score_fidelity_v3(*pair)
        assert result["available"] is False
        assert all(v is None for k, v in result.items() if k not in ("version", "available"))


def test_no_content():
    result = score_fidelity_v3("秘密ABC三零四", "秘密ABC304")
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
    assert not any(word in encoded for word in ("秘密", "abc", "304", "三零四"))
    assert all(type(v) in (int, bool, type(None)) for k, v in result.items() if k != "version")
