"""Offline calculation checks for literal quantities in a standalone question.

The language is deliberately small: exact decimal operands joined by one
operator, or an explicit comparison or interval. No extracted substring, unit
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
    "−": operator.sub,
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
    "≠": operator.ne,
    ">=": operator.ge,
    "≥": operator.ge,
    "大于等于": operator.ge,
    "大于或等于": operator.ge,
    "不小于": operator.ge,
    "不低于": operator.ge,
    "至少为": operator.ge,
    "<=": operator.le,
    "≤": operator.le,
    "小于等于": operator.le,
    "小于或等于": operator.le,
    "不大于": operator.le,
    "不高于": operator.le,
    "不超过": operator.le,
    "至多为": operator.le,
}
_DIGITS = "零一二三四五六七八九"
_DECIMAL = (
    r"(?:[0-9]{1,9}(?:\.[0-9]{1,6})?|"
    r"[零一二三四五六七八九十]{1,3}(?:点[零一二三四五六七八九]{1,6})?)"
)
_NUMBER = rf"(?:负|-|−)?{_DECIMAL}%?"
_REL = "|".join(map(re.escape, _RELATION))
_END = r" *(?:吗|呢|对吗)?[?？。]?"
_CLAIM = re.compile(
    rf"(?:请问|(?P<compute>请计算|请算一下|算一下|计算)|请判断)? *(?P<a>{_NUMBER}) *"
    rf"(?P<op>{'|'.join(map(re.escape, _BINARY))}) *(?P<b>{_NUMBER})"
    rf"(?: *(?:是否|会不会|是不是)? *(?P<rel>{_REL}) *(?P<c>{_NUMBER})"
    r"| *(?:等于|是|结果是|的结果是)?(?P<ask>多少|几|什么))?" + _END
)
_COMPARE = re.compile(
    rf"(?:请问|请判断)? *({_NUMBER}) *(?:是否|是不是)? *({_REL}) *({_NUMBER})" + _END
)
_INTERVAL = re.compile(
    rf"(?:请问|请判断)? *({_NUMBER}) *(?:是否|是不是)? *(?:属于|落在|在) *(?:区间)? *"
    rf"([\[(]) *({_NUMBER}) *[,，] *({_NUMBER}) *([\])]) *(?:内|里)?" + _END
)
_ANSWER = re.compile(
    rf"(?:最终结果|计算结果|结果|答案) *(?:为|是|等于) *({_NUMBER})"
    rf"(?: *[,，] *(?:也就是|即|也等于) *({_NUMBER}))?[。.!！]?"
)


def _quantity(s: str) -> Fraction:
    negative = s.startswith(("负", "-", "−"))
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


# Identify *application* of constraints independently of the domain. A pair
# of numbers alone can just be API versions, and repeated names are not
# numbers. Conversely cases involving sets or positions may contain no digits.
_VALUE = re.compile(r"[+-]?\d+(?:\.\d+)?|[零〇一二三四五六七八九十百千万两]+")
_ASK_RESULT = re.compile(
    r"多少|多[高宽长重快远大深]|几个|几种|有几|几次|第几|怎么算|咋算|"
    r"怎么[算分排取选]|分别[会应要有得显输是为取]|各[有是得取为占需剩]|"
    r"哪些|哪[个项些几条一]|留下|保留谁|排除谁|还剩|结果|得出|求出|"
    r"能.{0,7}吗|会.{0,7}吗|是否|可[以否].{0,7}吗|对吗|行吗"
)
_CONSTRAINT = re.compile(
    r"分别|当中|其中|另一个|其他|其余|同时|只要|只算|共有|只在|"
    r"恰好|只能|不得|不能|除去|除外|重复|相同|不同|没有|"
    r"限定|按照|但[是仍]?|满足|不含|至少|至多|正好|各自"
)


def applied_reasoning(text: str) -> bool:
    """Escalate concrete multi-input decisions, keeping concept lookups cheap."""
    s = "".join(text.split())
    # An exhaustive claim about the remaining possibilities has to survive
    # an exception search even if neither a number nor an operation was named.
    if re.search(r"一定都|必然都|无一例外|只可能|绝不会|全都|必定|永远不会", s) and re.search(
        r"除了|排除|除外|只要|其他|剩下|如果|忽略|仅凭|有人说|漏|例外|假如|条件", s
    ):
        return True
    if not _ASK_RESULT.search(s):
        return False
    parts = [p for p in re.split(r"[,，。;；?!？！、]", s) if p]
    values = _VALUE.findall(s)
    if len(values) >= 2 and (len(parts) >= 2 or len(s) >= 18):
        return True
    if len(parts) >= 3 and len(s) >= 22 and _CONSTRAINT.search(s):
        return True
    # Multiple named entities and competing conditions, even without ASR
    # punctuation. Do not store or forward an extracted list of entities.
    return len(s) >= 26 and len(_CONSTRAINT.findall(s)) >= 2


def _verdict(outcome: bool) -> str:
    return "所问比较成立。" if outcome else "所问比较不成立。"


def _comparison(question: str) -> str | None:
    if match := _COMPARE.fullmatch(question):
        a, relation, b = match.groups()
        return _verdict(_RELATION[relation](_quantity(a), _quantity(b)))
    if match := _INTERVAL.fullmatch(question):
        x, left, lo, hi, right = match.groups()
        value, lower, upper = map(_quantity, (x, lo, hi))
        if lower > upper:
            return None  # Do not silently reorder questionable endpoints.
        above = value >= lower if left == "[" else value > lower
        below = value <= upper if right == "]" else value < upper
        return _verdict(above and below)
    return None


def _binary_result(expr: re.Match[str]) -> Fraction | None:
    # Refuse dates, ranges, version numbers, IDs and isolated ratios.
    if expr["op"] in ("-", "−", "/") and not (expr["compute"] or expr["rel"] or expr["ask"]):
        return None
    return _BINARY[expr["op"]](_quantity(expr["a"]), _quantity(expr["b"]))


def calculation_evidence(question: str) -> str | None:
    """Return an independently computed fact, only on an unambiguous full parse."""
    if not (0 < len(question) <= 120):
        return None
    question = question.strip()
    match = _CLAIM.fullmatch(question)
    try:
        if not match:
            return _comparison(question)
        result = _binary_result(match)
        if result is None:
            return None
        proof = f"按原文字面量作精确有理数运算，左式结果为 {result}。"
        if match["rel"]:
            proof += _verdict(_RELATION[match["rel"]](result, _quantity(match["c"])))
        return proof
    except (ValueError, ZeroDivisionError):
        return None


def numeric_correction(question: str, answer: str) -> str | None:
    """Correct only an explicit final scalar for a standalone calculation.

    Do not judge bare numbers, comparisons, estimates, intermediate steps or
    a result with any trailing qualification. Never parse the evidence text.
    """
    if len(question) > 120 or not (claim := _ANSWER.fullmatch(answer.strip())):
        return None
    expr = _CLAIM.fullmatch(question.strip())
    if not expr or expr["rel"]:
        return None
    try:
        exact = _binary_result(expr)
        if exact is None:
            return None
        # Even a correct first value may be followed by a false equivalence.
        values = [_quantity(value) for value in claim.groups() if value is not None]
        if all(value == exact for value in values):
            return None
    except (ValueError, ZeroDivisionError):
        return None
    sign = "负" if exact < 0 else ""
    denominator = f"{exact.denominator}分之" if exact.denominator != 1 else ""
    return f"精确结果是{sign}{denominator}{abs(exact.numerator)}。"
