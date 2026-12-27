"""Offline denominator check using only the tracked JudgmentBench summary."""

from fractions import Fraction
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "docs/reviews/evaluation-v4-experts.md"
BLOCKS = ("拟合", "新任务", "新评者", "两者均未见")


def check():
    lines = SOURCE.read_text(encoding="utf-8").splitlines()
    header = (
        "| 数据块 | 任务数 | 实际评者数 | 比较数 | 单裁判命中 | "
        "八票多数命中 | 平票 | 全票一致仍有异议 |"
    )
    start = lines.index(header) + 2
    total = hits = 0
    for i, name in enumerate(BLOCKS):
        label, _, _, n, _, m, ties, dissent = map(str.strip, lines[start + i].strip("|").split("|"))
        n, m, ties = map(int, (n, m, ties))
        d, u = map(int, dissent.split("/"))
        a = u - d
        b, other = m - a, n - u - ties
        if not (label == name and 0 <= a <= u and 0 <= b <= other and ties >= 0 and min(u, other)):
            raise ValueError("Invalid or changed historical table")
        total += n
        hits += m
        unanimous = Fraction(a, u)
        split = Fraction(b, other)
        with_ties = Fraction(b, other + ties)
        print(
            f"{label} 8/8 {a}/{u} ({float(unanimous):.2%})  "
            f"5-7/8 {b}/{other} ({float(split):.2%})  "
            f"gap {float(100 * (unanimous - split)):+.2f}pp  "
            f"ties {ties}  4-7/8 {b}/{other + ties} ({float(with_ties):.2%})  "
            f"gap incl ties {float(100 * (unanimous - with_ties)):+.2f}pp"
        )
    if total != 1530 or f"{hits / total:.2%}" != "61.96%":
        raise ValueError("Disagreement with published full-panel totals")
    print(f"All assignments: {hits}/{total} ({hits / total:.2%})")


if __name__ == "__main__":
    check()
