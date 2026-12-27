"""Compare one self-contained quantitative observation, without inferring scope."""

import re
from decimal import Decimal

# Keep the entity, measured property and quantity linked (MeasEval, SemEval
# 2021 Task 8). Only consume known reporting phrases, never arbitrary modifiers.
_WHEN = r"(?:本次|这次)"
_REPORT = r"(?:统计|记录|实测|测得|观测到|测量|核对|盘点|清点|查到|采集到)"
_REPORTING = rf"(?:{_WHEN}|实际)?{_REPORT}"
_LINK = rf"(?:的|{_REPORTING}的|{_WHEN}的?)?"
_ASSIGN = (
    rf"(?:(?:{_REPORTING}(?:的?结果|值)?|{_WHEN}?(?:实际|核实))?"
    r"(?:为|是|=|：|:)|实测|测得|记录了|共计)"
)
_UNIT = r"(?:[a-zA-Zμµ°]+|[\u4e00-\u9fff]+)"
_QUANTITY = re.compile(
    r"(?P<number>[+-]?[0-9]+(?:\.[0-9]+)?)[ \t]*"
    rf"(?P<unit>(?:{_UNIT}(?:/{_UNIT})?|[%％‰])?)"
)

# Match a complete sentence skeleton. Bind names before looking for the number
# so that digits in equipment names or percentile labels are not observations.
# These private markers must never be accepted from the caller.
_S, _F, _V = "\x01", "\x02", "\x03"
_PAUSE = r" *+[，,：:] *+"
_BOUNDARY = r" *+[，,：:；;。] *+"
_RECORD = rf"(?:{_WHEN}的?)?(?:实测|统计|观测|测量)?(?:记录|结果)"
_EVIDENCE = rf"(?:(?:按|根据){_RECORD}(?:来看)?|{_RECORD}显示|经(?:过)?核对)"
_IDENTITY = rf"(?:这是|以上是)(?:{_WHEN}的?)?(?:实测|统计|观测|测量)(?:记录|结果)"
# A bare verb before the entity can also be an instruction to record a value.
_INTRO = (
    rf"(?:(?:{_EVIDENCE}|{_WHEN}{_REPORT}){_BOUNDARY}|"
    rf"{_REPORTING}(?:显示|的)|(?:{_WHEN}|实际)?(?:测得|观测到|查到|采集到))?"
)
_TOPIC = rf"(?:(?:呢|这一项|这个指标)?{_PAUSE}(?:{_EVIDENCE}{_PAUSE})?)?"
_PROPERTY = rf"{_S} *+{_LINK} *+{_F}"
_PREDICATE = rf" *+{_ASSIGN} *+{_V}"
_FORMS = (
    # Ordinary assignment or a subject introduced as a separate topic.
    rf"{_PROPERTY}{_TOPIC}{_PREDICATE}",
    rf"(?:关于|说到)?{_S}{_PAUSE}(?:{_EVIDENCE}{_PAUSE})?{_F}{_PREDICATE}",
    # Inversions still require an explicit copula or measurement predicate.
    rf"{_V}(?:{_PAUSE}这?)?是 *+{_PROPERTY}",
    rf"{_F}(?:这一项|这个指标|呢)?{_PAUSE}{_S}{_PREDICATE}",
)
_CLAIM = r" *+(?:" + "|".join(_FORMS) + ")"
_SENTENCE = re.compile(
    rf"(?:{_IDENTITY}{_BOUNDARY}{_CLAIM}|{_INTRO}{_CLAIM}(?:{_BOUNDARY}{_IDENTITY})?)"
)
_NUMBER = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")


def match_observation(text: str, subject: str, field: str, value: str) -> bool | None:
    """Return equality only for an explicit scalar with exactly the requested unit.

    Pass the complete observation including any qualifiers. The caller must
    separately verify source, ownership, record status and uniqueness. Never
    infer an omitted subject from a preceding clause or convert units.
    """
    if not all(isinstance(s, str) and s.strip() for s in (text, subject, field, value)):
        return None
    expected = _QUANTITY.fullmatch(value.strip())
    if not expected or re.search(
        r"待|未|存疑|估计|暂定|左右|以上|以下|以内|上下|前后|余|多|或|至", value
    ):
        return None
    if any(marker in text for marker in (_S, _F, _V)):
        return None
    sentence = text.strip().removesuffix("。").rstrip()
    if sentence.count(subject) != 1 or sentence.count(field) != 1:
        return None
    sentence = sentence.replace(subject, _S).replace(field, _F).replace("\t", " ")
    number = _NUMBER.search(sentence)
    if not number:
        return None
    # Any unmatched unit suffix, second value or scope qualifier remains
    # visible to the grammar. Never drop an unrecognised clause.
    tail = sentence[number.end() :].lstrip(" ")
    unit = expected["unit"]
    if not tail.startswith(unit):
        return None
    skeleton = sentence[: number.start()] + _V + tail[len(unit) :]
    if not _SENTENCE.fullmatch(skeleton):
        return None
    return Decimal(number[0]) == Decimal(expected["number"])
