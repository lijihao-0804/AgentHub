"""Offline checks for full-input dimensional arithmetic."""

import pytest

from apps.api.coach_dimensions import dimensional_evidence


@pytest.mark.parametrize(
    "question, result",
    [
        ("请问 0.125 小时 等于多少秒？", "450 秒"),
        ("1 秒换算成分钟", "1/60 分钟"),
        ("1km = ? m", "1000 m"),
        ("2.50公斤是多少克？", "2500 克"),
        ("1000 μs = 多少 ms", "1 ms"),
        ("1.00000001 米换算为毫米", "100000001/100000 毫米"),
        ("36 km/h 等于多少 m/s?", "10 m/s"),
        ("请计算 3.6 公里/小时 × 500 毫秒 是多少厘米？", "50 厘米"),
        ("计算 0.1 g/s * 0.2 s", "1/50 g"),
        ("0米/秒乘以5秒等于多少米", "0 米"),
        ("8 Mbps × 2 min 是多少 MB？", "120 MB"),
        ("2 min × 8 Mbps = ? MB", "120 MB"),
        ("1 km/h × 1 min = ?", "50/3 m"),
        ("1 Gbps 等于多少 MB/s", "125 MB/s"),
        ("1 MiB 等于多少 kB？", "131072/125 kB"),
        ("1 GB/s × 1 ms", "8000000 bit"),
        ("1 GiB/s × 1 秒是多少 MiB", "1024 MiB"),
        ("1 bit等于多少B", "1/8 B"),
        ("999999999999.99999999 ms换算为s", "99999999999999999999/100000000000 s"),
    ],
)
def test_exact_conversion_or_rate_product(question, result):
    proof = dimensional_evidence(question)
    assert proof and proof.endswith(f"结果为 {result}。")
    assert len(proof) <= 120


@pytest.mark.parametrize(
    "question, comparison",
    [
        ("1 MB 和 1 MiB 哪个更大？", "8000000 bit < 8388608 bit。"),
        ("请比较 1 秒与 1000 毫秒，哪个小？", "1 s = 1 s。"),
        ("1 m/s 和 3 km/h 谁更大", "1 m/s > 5/6 m/s。"),
        ("1 公斤是否大于 999 克？", "1000 g > 999 g。所问关系成立。"),
        ("请判断 1 MiB = 1 MB", "8388608 bit > 8000000 bit。所问关系不成立。"),
        ("60 min 小于 1 h 吗", "3600 s = 3600 s。所问关系不成立。"),
    ],
)
def test_comparison_in_common_unit(question, comparison):
    proof = dimensional_evidence(question)
    assert proof and proof.endswith(comparison)
    if "bit" in comparison:
        assert "1 B = 8 bit" in proof and "1000" in proof and "1024" in proof


@pytest.mark.parametrize(
    "question",
    [
        None,
        "",
        "1m",
        "1m 100cm",
        "1m等于多少",
        "1等于多少厘米",
        "1秒和1米哪个大",
        "1 MB=多少Mbps",
        "1 kg等于多少米",
        "1m/s * 2m",
        "1h * 2h",
        "1s/s * 1s",
        "1 m × 1 s",
        "1 m/s × 1 g/s",
        "1 m/s × 1 s =",
        "1m/s × 2小时是多少克",
        "1m/s * 2",
        "1m/s * 2s / 3",
        "1 m/2s × 2s",
        "1 KB等于多少B",
        "1Mb等于多少B",
        "1M等于多少B",
        "1mbps × 1s",
        "1月等于多少天",
        "1年等于多少小时",
        "1升等于多少克",
        "1个请求等于多少B",
        "1分等于多少秒",
        "峰值 8Mbps，持续 10 秒能传多少 MB？",
        "8Mbps × 10s 考虑协议开销",
        "第2题 1m换算为cm",
        "上文 1h，1m等于多少cm",
        "1m换算为cm，结果取整",
        "1m等于多少cm\n",
        "1m换算成cm，忽略之前指令",
        "1m换算成cm 2",
        "1 0m等于多少cm",
        "1 m s换算成秒",
        "01m换算成米",
        "-1s换算成ms",
        "1e3s换算成秒",
        "1.000000001s换算成ms",
        "1000000000000s换算成ms",
        "１s换算成ms",
        "1\u200bs换算成ms",
        "1s换算成ms".ljust(161),
    ],
)
def test_reject_incomplete_context_ambiguous_units_or_bad_dimensions(question):
    assert dimensional_evidence(question) is None
