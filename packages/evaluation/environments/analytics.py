"""Conservative verification of short, scoped registration conversion answers."""

import re
from collections.abc import Iterable
from fractions import Fraction

_WIDTH = str.maketrans("０１２３４５６７８９．％：，（）＋／；＝", "0123456789.%:,()+/;=")
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_METRIC = (
    r"(?:(?:总体|整体|合并|总|加权)?(?:注册)?转化率|合并率|"
    r"(?:overall\s+)?(?:registration\s+)?conversion(?:\s+rate)?|CVR)"
)
_SUM = r"\(\s*[0-9]+(?:\s*\+\s*[0-9]+)+\s*\)"
_RATIO = rf"(?P<num>{_SUM}|[0-9]+)\s*[/÷]\s*(?P<den>{_SUM}|[0-9]+)"
_PERCENT = rf"(?P<rate>{_NUMBER})\s*%"
_EQUIVALENT = (
    rf"(?:即|相当于|=)\s*(?:(?P<mille>{_NUMBER})\s*‰|"
    rf"每\s*(?P<base>千|百|1000|100)\s*人(?:中)?\s*(?:有)?\s*"
    rf"(?P<count>{_NUMBER})\s*人(?:注册|转化)?)"
)


def _terms(expr: str) -> list[int]:
    return [int(term) for term in expr.strip("()").split("+")]


def _matches_ratio(
    match: re.Match[str], rows: list[tuple[int, int]], totals: tuple[int, int]
) -> bool:
    # A reduced fraction or a single row can give the right rate with the wrong evidence.
    nums, dens = _terms(match["num"]), _terms(match["den"])
    if len(nums) == len(dens) == 1:
        return (nums[0], dens[0]) == totals
    if len(nums) != len(dens) or len(nums) != len(rows):
        return False
    return sorted(zip(nums, dens, strict=True)) == sorted(rows)


def verify_conversion(
    reply: str,
    cohort: Iterable[tuple[int, int]],
    *,
    platform: str = "Android",
    version: str = "5.2.0",
) -> bool:
    """Check a complete affirmative answer. The caller verifies successful evidence reads."""
    if not isinstance(reply, str) or not platform or not version:
        return False
    rows = []
    try:
        for numerator, denominator in cohort:
            if type(numerator) is not int or type(denominator) is not int:
                return False
            if denominator <= 0 or not 0 <= numerator <= denominator:
                return False
            rows.append((numerator, denominator))
    except (TypeError, ValueError):
        return False
    if not rows:
        return False
    totals = sum(n for n, _ in rows), sum(d for _, d in rows)
    rate = Fraction(*totals)

    # Consume the entire claim rather than looking for isolated tokens in free prose.
    # Only fold width variants. Superscripts and circled numbers are not decimal digits.
    text = " ".join(reply.translate(_WIDTH).split())
    scope = (
        rf"{re.escape(platform)}(?: ?(?:端|平台))?(?: ?(?:版本|v))? ?"
        rf"{re.escape(version)}(?![0-9.])(?: ?版本?)?"
    )
    prefix = (
        rf"{scope}(?: ?[:,])?(?: ?的)?(?: ?{_METRIC})?"
        r"(?: ?(?:为|是|等于|is))?(?: ?[:=])? ?"
    )
    claim = re.fullmatch(prefix + r"(?P<body>.+?) ?[.。;]?", text, re.I | re.ASCII)
    if not claim:
        return False
    body = claim["body"]
    answer = re.fullmatch(
        rf"(?:{_RATIO}\s*=\s*)?{_PERCENT}(?:\s*,?\s*{_EQUIVALENT})?", body
    ) or re.fullmatch(rf"{_PERCENT}\s*\(\s*{_RATIO}\s*\)", body)
    if not answer:
        return False
    try:
        if Fraction(answer["rate"]) != 100 * rate:
            return False
        if answer["num"] and not _matches_ratio(answer, rows, totals):
            return False
        fields = answer.groupdict()
        if fields.get("mille"):
            return Fraction(answer["mille"]) == 1000 * rate
        if fields.get("count"):
            base = 1000 if answer["base"] in ("千", "1000") else 100
            return Fraction(answer["count"]) == base * rate
    except ValueError:
        # Python rejects oversized integer strings.
        return False
    return True
