"""Offline calculation checks for literal quantities in a standalone question.

The language is deliberately small: exact decimal operands joined by one
operator, optionally followed by a comparison. No extracted substring, unit
guessing, user code, rounding, model call or external evaluator.
"""

import operator
import re
from fractions import Fraction

_BINARY = {
    "+": operator.add,
    "加": operator.add,
    "加上": operator.add,
    "-": operator.sub,
    "减": operator.sub,
    "减去": operator.sub,
    "*": operator.mul,
    "×": operator.mul,
    "乘": operator.mul,
    "乘以": operator.mul,
    "/": operator.truediv,
    "÷": operator.truediv,
    "除以": operator.truediv,
}
_RELATION = {
    ">": operator.gt,
    "大于": operator.gt,
    "<": operator.lt,
    "小于": operator.lt,
    "=": operator.eq,
    "等于": operator.eq,
    "不等于": operator.ne,
    ">=": operator.ge,
    "不小于": operator.ge,
    "至少为": operator.ge,
    "<=": operator.le,
    "不大于": operator.le,
    "不超过": operator.le,
}
_DIGITS = "零一二三四五六七八九"
_DECIMAL = (
    r"(?:[0-9]{1,9}(?:\.[0-9]{1,6})?|"
    r"[零一二三四五六七八九十]{1,3}(?:点[零一二三四五六七八九]{1,6})?)"
)
_NUMBER = rf"(?:负|-)?{_DECIMAL}%?"
_CLAIM = re.compile(
    rf"(?:请问|请计算|请算一下|算一下|计算|请判断)? *(?P<a>{_NUMBER}) *"
    rf"(?P<op>{'|'.join(map(re.escape, _BINARY))}) *(?P<b>{_NUMBER})"
    rf"(?: *(?:是否|会不会)? *(?P<rel>{'|'.join(_RELATION)}) *(?P<c>{_NUMBER})"
    r"| *(?:等于|是|结果是|的结果是)?(?:多少|几|什么))?"
    r"(?:吗|呢|对吗)?[?？。]?"
)


def _quantity(s: str) -> Fraction:
    negative = s.startswith(("负", "-"))
    value = s[int(negative) :].removesuffix("%")
    if value.isascii():
        number = Fraction(value)
    else:
        whole, _, decimal = value.partition("点")
        if whole in _DIGITS and len(whole) == 1:
            integer = _DIGITS.index(whole)
        elif re.fullmatch("[二三四五六七八九]?十[一二三四五六七八九]?", whole):
            tens, ones = whole.split("十")
            integer = 10 * _DIGITS.index(tens or "一") + _DIGITS.index(ones or "零")
        else:
            raise ValueError
        digits = "".join(str(_DIGITS.index(c)) for c in decimal)
        number = integer + Fraction(int(digits or "0"), 10 ** len(decimal))
    return (-number if negative else number) / (100 if s.endswith("%") else 1)


def calculation_evidence(question: str) -> str | None:
    """Return an independently computed fact, only on an unambiguous full parse."""
    if not (0 < len(question) <= 120):
        return None
    question = question.strip()
    match = _CLAIM.fullmatch(question)
    if not match:
        return None
    a, op, b, rel, c = match.groups()
    # Refuse dates, ranges, version numbers, IDs and isolated ratios.
    if op in ("-", "/") and not rel and re.fullmatch(r"[\d./ -]+[?？。]?", question):
        return None
    try:
        result = _BINARY[op](_quantity(a), _quantity(b))
        proof = f"按原文字面量作精确有理数运算，左式结果为 {result}。"
        if rel:
            outcome = _RELATION[rel](result, _quantity(c))
            proof += "所问比较成立。" if outcome else "所问比较不成立。"
        return proof
    except (ValueError, ZeroDivisionError):
        return None
