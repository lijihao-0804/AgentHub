"""Exact evidence for a whole, explicitly requested multi-operation expression."""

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
