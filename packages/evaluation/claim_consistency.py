"""Local arithmetic checks for the new judge, independent of claim protocol v1."""

import operator
import re
from fractions import Fraction
from itertools import pairwise

# Only compare quantities in the same dimension. Calendar months, currencies
# requiring exchange rates and percentage-point changes have no implied conversion.
_BYTE_POWERS = {"KB": 1, "MB": 2, "GB": 3, "TB": 4}
_UNITS = {
    "ratio": {
        "": 1,
        "%": Fraction(1, 100),
        "percent": Fraction(1, 100),
        "‰": Fraction(1, 1000),
        "‱": Fraction(1, 10000),
    },
    "time": {
        "毫秒": 1,
        "ms": 1,
        "milliseconds": 1,
        "millisecond": 1,
        "秒": 1000,
        "s": 1000,
        "seconds": 1000,
        "second": 1000,
        "分钟": 60000,
        "min": 60000,
        "minutes": 60000,
        "minute": 60000,
        "小时": 3600000,
        "h": 3600000,
        "hours": 3600000,
        "hour": 3600000,
        "天": 86400000,
        "days": 86400000,
        "day": 86400000,
    },
    "mass": {
        "毫克": 1,
        "mg": 1,
        "克": 1000,
        "g": 1000,
        "千克": 1000000,
        "公斤": 1000000,
        "kg": 1000000,
        "吨": 1000000000,
    },
    "length": {
        "毫米": 1,
        "mm": 1,
        "厘米": 10,
        "cm": 10,
        "米": 1000,
        "m": 1000,
        "千米": 1000000,
        "公里": 1000000,
        "km": 1000000,
    },
    "money": {"元": 1, "人民币": 1},
    "people": {"人": 1},
    "items": {"个": 1},
    "events": {"次": 1},
    "bytes": {
        "B": 1,
        "KiB": 1024,
        "MiB": 1024**2,
        "GiB": 1024**3,
        "TiB": 1024**4,
        **{unit: 1000**power for unit, power in _BYTE_POWERS.items()},
    },
}
_FACTORS = {u: (dim, scale) for dim, units in _UNITS.items() for u, scale in units.items()}
_UNIT_SUFFIXES = tuple(filter(None, _FACTORS))
_SCALE = {"": 1, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_UNIT = "|".join(sorted(_UNIT_SUFFIXES, key=len, reverse=True))
_NUMBER = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+(?![0-9])|[0-9]+)(?:\.[0-9]+)?|[+-]?\.[0-9]+"
_QUANTITY = re.compile(
    rf"每\s*(?P<base>百|千|万|[0-9]+)\s*人(?:中)?\s*(?:有)?\s*(?P<count>{_NUMBER})\s*人"
    rf"|(?P<parts>百|千|万)分之\s*(?P<share>{_NUMBER})"
    rf"|(?P<number>{_NUMBER})(?:\s*/\s*(?P<den>[0-9]+)(?![0-9.])|\s*(?P<unit>{_UNIT})"
    rf"|\s*(?P<scale>[百千万亿])(?:\s*(?P<scaled_unit>{_UNIT}))?)?"
)
_OPS = {
    operator.eq: (
        "=",
        "==",
        "即",
        "即为",
        "也就是",
        "也即",
        "等于",
        "相当于",
        "换算为",
        "换算成",
        "折合",
        "折合为",
        "等价于",
        "也就是说",
        "equals",
        "equivalent to",
    ),
    operator.lt: ("<", "小于", "低于", "少于", "less than"),
    operator.gt: (">", "大于", "高于", "超过", "多于", "greater than", "more than"),
    operator.le: ("<=", "≤", "不超过", "不高于", "小于等于", "至多", "at most"),
    operator.ge: (">=", "≥", "不低于", "不少于", "大于等于", "至少", "at least"),
}
_RELATION = {word: op for op, words in _OPS.items() for word in words}
_COMPARISONS = {
    "大": (operator.gt, None),
    "高": (operator.gt, None),
    "多": (operator.gt, None),
    "小": (operator.lt, None),
    "低": (operator.lt, None),
    "少": (operator.lt, None),
    "重": (operator.gt, ("mass",)),
    "轻": (operator.lt, ("mass",)),
    "长": (operator.gt, ("length", "time")),
    "短": (operator.lt, ("length", "time")),
}
_AMBIGUOUS = re.compile(
    r"假设|如果|若|可能|约|大概|近似|左右|大致|是否|并非|不是|不等于|并不|错误|误写|"
    r"不对|不满足|不可能|不一定|不意味着|据称|反例|误认为|声称|假如|不妨设|[≈~]|"
    r"不成立|不能|不应|不代表|不正确|[?？“”「」\x22\x60]|"
    r"\b(?:if|about|roughly|approximately|not|wrong|false|may|might)\b",
    re.I,
)
_WIDTH = str.maketrans("０１２３４５６７８９．％，＝＜＞＋－−", "0123456789.%,=<>+--")


def _value(match: re.Match[str], *, binary: bool = False) -> tuple[str, Fraction] | None:
    if match["parts"]:
        return "ratio", Fraction(match["share"].replace(",", "")) / _SCALE[match["parts"]]
    if match["base"]:
        base = _SCALE.get(match["base"]) or int(match["base"])
        return ("ratio", Fraction(match["count"].replace(",", "")) / base) if base else None
    unit = match["unit"] or match["scaled_unit"] or ""
    dim, factor = _FACTORS[unit]
    if binary and unit in _BYTE_POWERS:
        factor = 1024 ** _BYTE_POWERS[unit]
    number = Fraction(match["number"].replace(",", ""))
    if match["den"]:
        den = int(match["den"])
        return ("ratio", number / den) if den else None
    return dim, number * _SCALE[match["scale"] or ""] * factor


def _contradiction(sentence: str) -> bool:
    if _AMBIGUOUS.search(sentence):
        return False
    for left, right in pairwise(_QUANTITY.finditer(sentence)):
        link = sentence[left.end() : right.start()].strip().removeprefix(",").strip().lower()
        link = link.removeprefix("is ")
        if link not in _RELATION and link != "比":
            continue
        before = sentence[max(0, left.start() - 32) : left.start()].rstrip()
        after = sentence[right.end() : right.end() + 32].lstrip()
        a, b = _value(left), _value(right)
        if not a or not b or a[0] != b[0]:
            continue
        op = _RELATION.get(link)
        if link == "比" and after[:1] in _COMPARISONS:
            op, dimensions = _COMPARISONS[after[0]]
            if dimensions and a[0] not in dimensions:
                continue
            after = after[1:].lstrip()
        elif right["base"] and after in {"注册", "转化", "完成注册"}:
            after = ""
        if not op:
            continue
        # Do not interpret a fragment of a formula, range or unknown compound unit.
        if re.search(
            r"(?:[0-9.+*/×÷^%\-~至到]|[0-9][eE,:]|至少|至多|最多|不少于|不超过|低于|高于)$",
            before,
        ):
            continue
        if before.endswith(_UNIT_SUFFIXES) and re.search(r"\d\s*[^\d\s]+$", before):
            continue
        if after and not after.startswith((",", "、", ")", "）", *tuple(_RELATION))):
            continue
        if op(a[1], b[1]):
            continue
        # GB/MB can be colloquial binary units. Require both interpretations to fail.
        if a[0] == "bytes":
            x, y = _value(left, binary=True), _value(right, binary=True)
            if x and y and op(x[1], y[1]):
                continue
        return True
    return False


def check_quantity_consistency(text: str) -> str:
    """Veto explicit incompatible quantities only. Silence never establishes truth."""
    if not isinstance(text, str):
        return "UNKNOWN"
    for sentence in re.split(r"[。！!;；\n]|\.(?![0-9])", text.translate(_WIDTH)):
        try:
            if _contradiction(sentence):
                return "CONTRADICTED"
        except ValueError:  # Oversized integer literal.
            continue
    return "UNKNOWN"
