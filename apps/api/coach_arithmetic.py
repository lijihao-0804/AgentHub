"""Exact evidence for a whole, explicitly requested multi-operation expression."""

import operator
import re
from fractions import Fraction

_REQUEST = re.compile(
    r"(?P<ask>请计算|计算|请算一下|算一下|求值|请问)?[ ]*"
    r"(?P<expr>[0-9.+*/×÷()（） −-]+)"
    r"(?:(?P<result>(?:的结果是|结果是|等于|是)?(?:多少|几))?[?？。]?|(?P<blank>=[ ]*[?？]))"
)
_SYMBOLS = str.maketrans("（）×÷−", "()*/-")
_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?")
_MAX_DEPTH = 8
_MAX_OPS = 16


class _Parser:
    def __init__(self, expression: str):
        self.text = expression
        self.pos = 0
        self.operations = 0

    def _take(self, choices: str) -> str:
        while self.pos < len(self.text) and self.text[self.pos] == " ":
            self.pos += 1
        if self.pos < len(self.text) and self.text[self.pos] in choices:
            self.pos += 1
            return self.text[self.pos - 1]
        return ""

    def _operand(self, depth: int) -> Fraction:
        sign = -1 if self._take("+-") == "-" else 1
        if self._take("("):
            if depth >= _MAX_DEPTH:
                raise ValueError
            value = self.expression(depth + 1)
            if not self._take(")"):
                raise ValueError
            return sign * value
        number = _NUMBER.match(self.text, self.pos)
        if not number:
            raise ValueError
        self.pos = number.end()
        return sign * Fraction(number[0])

    def _count_operation(self) -> None:
        self.operations += 1
        if self.operations > _MAX_OPS:
            raise ValueError

    def _product(self, depth: int) -> Fraction:
        value = self._operand(depth)
        while op := self._take("*/"):
            self._count_operation()
            right = self._operand(depth)
            value = value * right if op == "*" else value / right
        return value

    def expression(self, depth: int = 0) -> Fraction:
        value = self._product(depth)
        while op := self._take("+-"):
            self._count_operation()
            right = self._product(depth)
            value = value + right if op == "+" else value - right
        return value


def arithmetic_evidence(question: str) -> str | None:
    """Abstain on ambiguous notation, incomplete parses or unsupported requests."""
    if not isinstance(question, str) or not 0 < len(question) <= 160:
        return None
    match = _REQUEST.fullmatch(question.strip(" "))
    if not match or (match["ask"] in (None, "请问") and not (match["result"] or match["blank"])):
        return None
    raw = match["expr"]
    # A date or an identifier can look like a chain of subtractions/divisions.
    # Keep whitespace in the parser so separate digits never form a new literal.
    compact = raw.replace(" ", "").replace("−", "-")
    if re.fullmatch(r"[+-]?[0-9./-]+", compact) or re.search(
        r"[0-9]+[-/][0-9]+[-/][0-9]+", compact
    ):
        return None
    parser = _Parser(raw.translate(_SYMBOLS))
    try:
        value = parser.expression()
    except (ValueError, ZeroDivisionError):
        return None
    if parser.pos != len(parser.text) or parser.operations < 2:
        return None
    return f"按原文字面量作精确有理数运算，算式结果为 {value}。"


_RELATIONS = {
    "=": operator.eq,
    "＝": operator.eq,
    "等于": operator.eq,
    "是": operator.eq,
    "为": operator.eq,
    "是不是": operator.eq,
    "!=": operator.ne,
    "≠": operator.ne,
    "不等于": operator.ne,
    ">": operator.gt,
    "大于": operator.gt,
    "<": operator.lt,
    "小于": operator.lt,
    ">=": operator.ge,
    "≥": operator.ge,
    "大于等于": operator.ge,
    "大于或等于": operator.ge,
    "不小于": operator.ge,
    "至少为": operator.ge,
    "<=": operator.le,
    "≤": operator.le,
    "小于等于": operator.le,
    "小于或等于": operator.le,
    "不大于": operator.le,
    "不超过": operator.le,
}
_SIDE = r"[0-9.+*/×÷()（） −-]+"
_COMPARISON = re.compile(
    r"(?:(?:请问|请?(?:判断|验证|核对|验算|计算|算一下|求值))[：:]?)?"
    rf"(?P<left>{_SIDE})(?:(?:的)?结果 *)?(?:是否 *|是不是 *)?"
    rf"(?P<relation>{'|'.join(map(re.escape, _RELATIONS))})"
    rf"(?P<right>{_SIDE})"
    r"(?:吗|[，,]? *(?:对吗|对不对|(?:成立|正确)吗|是否(?:成立|正确)))?[?？。]?"
)
_DATE_OR_ID = re.compile(
    r"[0-9]+([-/])[0-9]+\1[0-9]+"
    r"|(?<![0-9.])(?:19|20)[0-9]{2}[-/](?:[1-9]|1[0-2])(?![0-9.])"
)


def comparison_evidence(question: str) -> str | None:
    """Verify one complete numeric claim, sharing the operation budget across sides."""
    if not isinstance(question, str) or not 0 < len(question) <= 160:
        return None
    match = _COMPARISON.fullmatch(question.strip(" "))
    if not match:
        return None
    left, right = match["left"], match["right"]
    for side in (left, right):
        # Date/identifier chains remain ambiguous even inside parentheses.
        compact = side.replace(" ", "").replace("−", "-")
        if _DATE_OR_ID.search(compact):
            return None
    # A delimiter outside the expression grammar keeps both parses on one
    # counter and prevents a parenthesis from spanning the comparison.
    parser = _Parser(f"{left}={right}".translate(_SYMBOLS))
    try:
        lhs = parser.expression()
        if not parser._take("="):
            return None
        rhs = parser.expression()
    except (ValueError, ZeroDivisionError):
        return None
    if parser.pos != len(parser.text) or parser.operations < 2:
        return None
    verdict = "成立" if _RELATIONS[match["relation"]](lhs, rhs) else "不成立"
    return f"按原文字面量作精确有理数运算，左式结果为 {lhs}，右式结果为 {rhs}。所问比较{verdict}。"
