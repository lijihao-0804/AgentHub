"""Minimal synthetic contrasts for local arithmetic vetoes."""

import pytest

from packages.evaluation.claim_consistency import check_quantity_consistency


@pytest.mark.parametrize(
    "template,correct,wrong",
    [
        ("注册率为12.5%，即每千人{}人。", "125", "12.5"),
        ("比例3/40=7.5%=每千人{}人转化。", "75", "7.5"),
        ("百分之2.5=千分之{}", "25", "250"),
        ("占比为2.4%，相当于每1000人中有{}人", "24", "240"),
        ("每百人中有8人，换算为{}%", "8", "0.08"),
        ("占比 ０．５％＝{}‰", "5", "50"),
        ("比例为 0.125 = 12.5% = {}", "0.125", "1.25"),
        ("时长是5天，等于{}小时。", "120", "5"),
        ("时长是5天。因为 1小时 = 60分钟 = {}秒。", "3600", "360"),
        ("延迟 0.8 s = {} ms", "800", "80"),
        ("质量 1.5 kg 等于 {} g", "1500", "150"),
        ("长度2千米=2,000米={}厘米", "200000", "2000"),
        ("总计 1.25 万元，即 {} 元", "12500", "1250"),
        ("总量 0.3 亿人 = {}万人", "3000", "300"),
        ("容量 2 MiB = {} KiB", "2048", "2000"),
        ("1 GB = {} MB", "1000", "100"),
        ("2 GB = {} MB", "2048", "20480"),
        ("1 GB is {} 100 MB", "greater than", "less than"),
        ("8% {} 10%", "<", ">"),
        ("-2.5 {} -3", ">", "<"),
        ("120 秒{}2分钟", "≥", ">"),
        ("1小时{}60分钟", "不超过", "小于"),
        ("时长5天，{}3天。", "高于", "低于"),
        ("2千克比1500克{}", "重", "轻"),
        ("12% 比 0.2 {}", "低", "高"),
        ("1 day is correct. 1 day {} 25 hours.", "less than", "greater than"),
    ],
)
def test_same_claim_changed_explanation(template, correct, wrong):
    assert check_quantity_consistency(template.format(correct)) == "UNKNOWN"
    assert check_quantity_consistency(template.format(wrong)) == "CONTRADICTED"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "周期最多5天。",
        "这一说法没有证据。",
        "转化率为12.5%。上个月每千人有12.5人。",
        "甲为5天，乙为6天。",
        "增长率 12%，即增加2个百分点",
        "1美元=7元",
        "1个月=30天",
        "1 GB = 1024 MB",
        "1 GB > 1010 MB",
        "1 GB < 1010 MB",
        "3米/秒 = 10.8公里/小时",
        "1/2 = 0.5",
        "2 + 3 = 5",
        "2kg+3kg=5kg",
        "1小时30分钟=90分钟",
        "0/0=1",
        "1分钟至5分钟，低于3分钟",
        "1分钟比2分钟轻",
        "1米=100厘米=1,000毫米",
        "2=1+1",
        "1e3 = 1000",
        "版本 5.2.0 = 5.2",
        "1.5小时约等于2小时",
        "如果 1小时=1分钟，会怎样？",
        "“1小时=1分钟”是错误的。",
        "1小时不是1分钟",
        "2小时=120分钟吗？",
        "1分钟=60秒=60000毫秒",
        "每0人有3人=2%",
        "用户数为0，转化率未知。",
    ],
)
def test_uncertain_or_incomplete_claims_are_not_false(text):
    assert check_quantity_consistency(text) == "UNKNOWN"
