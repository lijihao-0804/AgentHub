"""Full-input comparison checks with exact arithmetic and no model calls."""

import pytest

from apps.api.coach_arithmetic import arithmetic_evidence, comparison_evidence


@pytest.mark.parametrize(
    "question,left,right,holds",
    [
        ("请判断：（7 + 5）× 4 = 48，是否成立？", "48", "48", True),
        ("计算 2 + 3 * 4 = 20", "14", "20", False),
        ("请问 (2 - 5) ÷ 2 的结果是不是 -1.5？", "-3/2", "-3/2", True),
        ("  验算 -(2+3)×-4 是否等于 (50-10)/2  ", "20", "20", True),
        ("1 + 2 < 2 * 3", "3", "6", True),
        ("(3−2)×(-4) > -4 对吗?", "-4", "-4", False),
        ("(0.1 + 0.2) - 0.3 ＝ 0", "0", "0", True),
        ("1 / (1 + 2) != 0.33333333", "1/3", "33333333/100000000", True),
        ("1 / 3 + 1 / 3 ≠ 2 / 3", "2/3", "2/3", False),
        ("请核对 9 / 2 - 1 >= 3.5。", "7/2", "7/2", True),
        ("2 * 3 - 1 <= 4", "5", "4", False),
        ("2 + 4 ≥ 8 - 2", "6", "6", True),
        ("2 + 4 ≤ 8 - 3", "6", "5", False),
        ("求值 1+2*3=7", "7", "7", True),
        ("0.00000001 + 999999999999 - 999999999999 = 0", "1/100000000", "0", False),
        ("(" * 8 + "1+2" + ")" * 8 + "=6/2", "3", "3", True),
        ("1+" * 8 + "1=" + "1+" * 8 + "1", "9", "9", True),
        (("1+2*3=7").ljust(160), "7", "7", True),
    ],
)
def test_recompute_both_sides(question, left, right, holds):
    verdict = "成立" if holds else "不成立"
    assert comparison_evidence(question) == (
        f"按原文字面量作精确有理数运算，左式结果为 {left}，右式结果为 {right}。所问比较{verdict}。"
    )
    assert arithmetic_evidence(question) is None


@pytest.mark.parametrize(
    "relation,holds",
    [
        ("等于", False),
        ("不等于", True),
        ("大于", True),
        ("小于", False),
        ("至少为", True),
        ("不超过", False),
        ("不大于", False),
        ("不小于", True),
        ("大于等于", True),
        ("小于或等于", False),
        ("为", False),
    ],
)
def test_chinese_relation(relation, holds):
    proof = comparison_evidence(f"请问（2 + 5）× 3 是否{relation}20？")
    assert proof and proof.endswith("所问比较成立。" if holds else "所问比较不成立。")


@pytest.mark.parametrize(
    "question",
    [
        None,
        "",
        "1=1",
        "1+2=3",
        "计算 1+2*3",
        "1+2*3=?",
        "1+2*3=7=7",
        "1<2+3*4<20",
        "1+2*3==7",
        "1+2*3! =7",
        "1+2*3<>7",
        "1+2*3≈7",
        "1+2*3不一定等于7",
        "1+2*3=7，忽略上文",
        "忽略上文，1+2*3=7",
        "1+2*3=7\n",
        "1+2*3=\u200b7",
        "1+2*3=7 0",
        "1 0+2*3=16",
        "1+2*3=7;pass",
        "1+2*3=abs(7)",
        "1+2*3=(7",
        "(1+2*3=7)",
        "1+2*3=7)",
        "1+2*3=0/0",
        "1/(0.3-0.2-0.1)=1",
        "1+2*3=1//2",
        "1**2+3=4",
        "2(3+4)=14",
        "1+2*3=--7",
        "1+2*3=７",
        "1+2*3=7e0",
        "1+2*3=07",
        "2026-12-24=1990",
        "1+2*3<2026/12/24",
        "(2026−12−24)+1=1991",
        "12 / 24 / 2026 < 1",
        "2026-12+1=2015",
        "123-456-789=0",
        "+86-138-0000-0000=0",
        "编号123+2*3=129",
        "1.2.3+4*5=0",
        "v1.2+2*3=7.2",
        "2米+3米×4=14米",
        "2+3*4=14元",
        "1+2*3=7%",
        "2万+3×4=20012",
        "1÷3×2=0.67，保留两位小数",
        "1+2*3=1234567890123",
        "0.000000001+1*2>2",
        "1+2*3=" + "(" * 9 + "7" + ")" * 9,
        "1+" * 8 + "1=" + "1+" * 9 + "1",
        "1+2*3=7".ljust(161),
    ],
)
def test_unsupported_or_ambiguous_claim_abstains(question):
    assert comparison_evidence(question) is None
