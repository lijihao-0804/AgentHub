"""Bounded, scope-independent quantity candidates in caller-normalized text."""

import re
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact
from unicodedata import normalize

from packages.core import project_quantities as q


@dataclass(frozen=True, slots=True)
class QuantitySpan:
    start: int
    end: int
    value: Decimal


_PREFIX = re.compile(r"([百千万])分之[ \t]*$")
_PREFIX_UNIT = {"百": "%", "千": "‰"}
_JOIN = r"(?:至|到|[-~–—−±+×/∼‐‑‒﹣])"
_NUMBER_START = rf"(?:[ \t]*(?:百分之|千分之)?[ \t]*[{q._CHARS}])"

_RANGE_START = re.compile(_JOIN + _NUMBER_START)
_MEASURE = "|".join(u for group in q._SCALES for u in group)
_RANGE_END = re.compile(rf"[{q._CHARS}]\s*(?:{_MEASURE}|[a-zA-Zμ°%‰]+)?\s*{_JOIN}$")
_EXTRA_UNIT = re.compile(rf"(?:{_MEASURE}|个|人|次|台|枚|分之|百分点|成)")
_MIXED_LEFT = re.compile(rf"[{q._CHARS}]\s*(?:{_MEASURE})$")
_MIXED_RIGHT = re.compile(rf"[{q._CHARS}]+\s*(?:{_MEASURE})")
_EXTENSION = re.compile(r"[/·⋅*^×÷%‰°μ⁄∕]|每|平方|立方|[a-zA-Z0-9_]")


def _boundary(text: str, start: int, end: int, unit: str, physical: bool) -> bool:
    if not q._bounded(text, start, end, unit):
        return False
    left, right = text[:start].rstrip(), text[end:].lstrip()
    if _RANGE_END.search(left) or _RANGE_START.match(right):
        return False
    if left.endswith(("到", "至")) and left[:-1].rstrip().endswith(unit):
        return False
    if unit in ("%", "‰") and _EXTRA_UNIT.match(right):
        return False
    if left.endswith(("减", "負", "除以", "分之", "÷", "∼", "‐", "‒", "⁄", "∕")):
        return False
    if any(c.startswith(unit) and (unit + right).startswith(c) for c in q._COMPOUNDS if c != unit):
        return False
    if _EXTENSION.match(right) or right.startswith(("半", "倍", "亿", "兆", "分之")):
        return False
    if physical and (
        _MIXED_LEFT.search(left)
        or _MIXED_RIGHT.match(right)
        or _EXTRA_UNIT.match(right)
        or right.startswith("钟")
    ):
        return False
    return True


def _convert(value: Decimal, factor: int, target: int) -> Decimal | None:
    # Same precision limits as comparable_literals. Ignore ambient rounding modes.
    if len(value.as_tuple().digits) > 15:
        return None
    ctx = Context(prec=21, traps=[Inexact])
    try:
        return ctx.divide(ctx.multiply(value, factor), target)
    except Inexact:
        return None


def spans(text: str, unit: str) -> tuple[QuantitySpan, ...]:
    """Return unsigned observations in source order, with half-open unit-inclusive offsets."""
    if not isinstance(text, str) or not isinstance(unit, str):
        return ()
    if len(text) > 420 or len(unit) > q._MAX_UNIT:
        return ()
    unit = normalize("NFKC", unit).strip()
    if len(unit) > q._MAX_UNIT or not q._UNIT.fullmatch(unit):
        return ()
    scale = next((s for s in q._SCALES if unit in s), None)
    sources = scale or {unit: 1}
    result = []
    for run in q._RUN.finditer(text):
        if len(run[0]) > q._MAX_NUMBER:
            return ()
        start, pos = run.span()
        prefix = _PREFIX.search(text[:start])
        if prefix:
            if _PREFIX_UNIT.get(prefix[1]) != unit:
                continue
            start, end = prefix.start(), pos
            source = unit
            token = run[0]
        else:
            # 千 in 三千克 belongs to the unit. Never retry as 三千 + 克.
            for source in sources:
                pos = run.end()
                if source[0] in "十百千万点" and text.startswith(source, pos - 1):
                    pos -= 1
                token = text[start:pos]
                if token.endswith("千") and source in ("克", "米", "瓦", "焦", "赫兹", "帕"):
                    if text.startswith(source, pos):
                        continue
                while pos < len(text) and text[pos] in " \t":
                    pos += 1
                if text.startswith(source, pos):
                    end = pos + len(source)
                    break
            else:
                continue
        if not _boundary(text, start, end, source, scale is not None):
            continue
        value = q._parse(token)
        if value is None:
            continue
        if scale:
            value = _convert(value, scale[source], scale[unit])
            if value is None:
                continue
        result.append(QuantitySpan(start, end, value))
        if len(result) > q._MAX_MATCHES:
            return ()
    return tuple(result)
