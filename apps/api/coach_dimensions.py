"""Exact evidence for standalone unit conversions, comparisons and rate products."""

import re
from fractions import Fraction

# Each scale converts to the named base unit. Case matters for bits and bytes.
_UNITS: dict[str, tuple[str, Fraction]] = {}
for _base, _scale, _names in (
    ("s", Fraction(1, 1_000_000), "μs 微秒"),
    ("s", Fraction(1, 1000), "ms 毫秒"),
    ("s", 1, "s 秒"),
    ("s", 60, "min 分钟"),
    ("s", 3600, "h 小时"),
    ("m", Fraction(1, 1000), "mm 毫米"),
    ("m", Fraction(1, 100), "cm 厘米"),
    ("m", 1, "m 米"),
    ("m", 1000, "km 千米 公里"),
    ("g", Fraction(1, 1000), "mg 毫克"),
    ("g", 1, "g 克"),
    ("g", 1000, "kg 千克 公斤"),
    ("bit", 1, "bit 比特"),
    ("bit", 8, "B 字节"),
):
    for _name in _names.split():
        _UNITS[_name] = (_base, Fraction(_scale))

for _radix, _prefixes in ((1000, ("k", "M", "G", "T")), (1024, ("Ki", "Mi", "Gi", "Ti"))):
    for _power, _prefix in enumerate(_prefixes, 1):
        for _symbol in ("bit", "B"):
            _UNITS[_prefix + _symbol] = ("bit", _UNITS[_symbol][1] * _radix**_power)

_NUMBER = r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?"
_BIT_RATES = {"bps", "kbps", "Mbps", "Gbps", "Tbps"}
_ATOM = "|".join(_UNITS)
_UNIT = rf"(?:(?:{_ATOM})(?:/(?:{_ATOM}))?|{'|'.join(sorted(_BIT_RATES))})"
_LEFT = rf"(?P<a>{_NUMBER}) *(?P<u>{_UNIT})"
_RIGHT = rf"(?P<b>{_NUMBER}) *(?P<v>{_UNIT})"
_TARGET = rf"(?P<target>{_UNIT})"
_CONVERT = re.compile(
    rf"(?:请问|请计算|计算)? *{_LEFT} *"
    rf"(?:(?:等于|是|=|换算成|换算为)? *(?:多少|几)|换算成|换算为|= *[?？]) *{_TARGET}"
)
_COMPARE = re.compile(
    rf"(?:请问|请比较|比较)? *{_LEFT} *(?:和|与) *{_RIGHT} *[，,]? *(?:哪个|谁)(?:更)?(?:大|小)"
)
_RELATION = re.compile(
    rf"(?:请问|请判断)? *{_LEFT} *(?:是否)? *(?P<op>等于|大于|小于|>|<|=) *{_RIGHT} *(?:吗|对吗)?"
)
_PRODUCT = re.compile(
    rf"(?:请问|请计算|计算)? *{_LEFT} *(?:×|\*|乘以) *{_RIGHT}"
    rf"(?: *(?:(?:等于|是|=)? *(?:多少|几)|= *[?？]) *(?:{_TARGET})?)?"
)


def _unit(name: str) -> tuple[str, Fraction] | None:
    if name in _BIT_RATES:
        name = name[:-3] + "bit/s"
    numerator, slash, denominator = name.partition("/")
    if numerator not in _UNITS:
        return None
    base, scale = _UNITS[numerator]
    if not slash:
        return base, scale
    duration = _UNITS.get(denominator)
    if not duration or duration[0] != "s" or base == "s":
        return None
    return base + "/s", scale / duration[1]


def _basis(base: str) -> str:
    if base.startswith("bit"):
        return "按 1 B = 8 bit，k/M/G/T 每级 1000 倍，Ki/Mi/Gi/Ti 每级 1024 倍，"
    return "按精确单位换算，"


def dimensional_evidence(question: str) -> str | None:
    """Only evaluate complete, dimensionally consistent literal requests."""
    if not isinstance(question, str) or not 0 < len(question) <= 160:
        return None
    text = question.strip(" ")
    # A question mark directly after '=' is an operand placeholder.
    if text.endswith(("?", "？", "。")) and not text[:-1].rstrip(" ").endswith("="):
        text = text[:-1].rstrip(" ")
    match = (
        _CONVERT.fullmatch(text)
        or _COMPARE.fullmatch(text)
        or _RELATION.fullmatch(text)
        or _PRODUCT.fullmatch(text)
    )
    if not match:
        return None
    left = _unit(match["u"])
    if not left:
        return None
    base, scale = left
    value = Fraction(match["a"]) * scale
    if match.re is not _CONVERT:
        right = _unit(match["v"])
        if not right:
            return None
        other = Fraction(match["b"]) * right[1]
        if match.re in (_COMPARE, _RELATION):
            if right[0] != base:
                return None
            sign = ">" if value > other else "<" if value < other else "="
            proof = f"{_basis(base)}按原顺序比较为 {value} {base} {sign} {other} {base}。"
            if match.re is _RELATION:
                op = {"等于": "=", "大于": ">", "小于": "<"}.get(match["op"], match["op"])
                proof += "所问关系成立。" if op == sign else "所问关系不成立。"
            return proof
        rate, duration = (right[0], base) if base == "s" else (base, right[0])
        if not rate.endswith("/s") or duration != "s":
            return None
        base = rate.removesuffix("/s")
        value *= other
    target = match["target"] or base
    unit = _unit(target)
    if not unit or unit[0] != base:
        return None
    return f"{_basis(base)}结果为 {value / unit[1]} {target}。"
