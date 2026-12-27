"""Literal checks for already scoped observations. No inference or unit conversion."""

import re
import unicodedata
from decimal import Decimal

_MAX_TEXT = 16_384
_MAX_UNIT = 32
_MAX_NUMBER = 64
_MAX_MATCHES = 128

_DIGIT = {c: str(i) for i, c in enumerate("零一二三四五六七八九")}
_DIGIT.update({"〇": "0", "两": "2"})
_PLACE = {"十": 10, "百": 100, "千": 1000}
_CHARS = "0-9." + "".join(_DIGIT) + "十百千万点"
_RUN = re.compile(rf"[{_CHARS}]+")
_ARABIC = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_UNIT = re.compile(r"[A-Za-zμ°%\u4e00-\u9fff‰]+[0-9]*(?:/[A-Za-zμ\u4e00-\u9fff]+)?")
# A classifier can introduce a noun without whitespace. Only reject known
# compound unit continuations rather than demanding a word boundary in Han.
_COMPOUNDS = ("人次", "人天", "人年", "台次", "车次", "架次", "分钟", "小时", "百分点")


def _section(s: str) -> int | None:
    """A nonzero Chinese group below 10,000 with descending place markers."""
    if not s:
        return None
    total, previous = 0, 10_000
    digit = ""
    gap = False
    for c in s:
        if c == "零":
            if not total or gap or digit:
                return None
            gap = True
        elif c in _DIGIT:
            if digit:
                return None
            digit = c
        elif c in _PLACE:
            place = _PLACE[c]
            if not digit and not (place == 10 and not total):
                return None
            if place >= previous or (total and gap != (previous > 10 * place)):
                return None
            if digit == "两" and place == 10:
                return None
            total += int(_DIGIT[digit] if digit else "1") * place
            previous, digit, gap = place, "", False
        else:
            return None
    if digit:
        if total and (gap != (previous > 10) or digit == "两"):
            return None
        return total + int(_DIGIT[digit])
    return None if gap else total


def _integer(s: str) -> str | None:
    if not s:
        return None
    if all(c in _DIGIT for c in s):
        if len(s) > 1 and "两" in s:
            return None
        return "".join(_DIGIT[c] for c in s)
    high, wan, low = s.partition("万")
    head = _section(high)
    if head is None:
        return None
    if not wan:
        return str(head)
    if not low:
        return str(head * 10_000)
    tail = _section(low.removeprefix("零"))
    if tail is None or low.startswith("零") != (tail < 1000):
        return None
    return str(head * 10_000 + tail)


def _parse(token: str) -> Decimal | None:
    if _ARABIC.fullmatch(token):
        return Decimal(token)
    whole, point, fraction = token.replace("〇", "零").partition("点")
    integer = _integer(whole)
    if integer is None:
        return None
    if not point:
        return Decimal(integer)
    if not fraction or any(c not in _DIGIT or c == "两" for c in fraction):
        return None
    return Decimal(integer + "." + "".join(_DIGIT[c] for c in fraction))


def _bounded(text: str, start: int, end: int, unit: str) -> bool:
    # Do not rescue the trailing digits of a signed, grouped or compound number.
    before = text[:start].rstrip(" \t")
    if before:
        last = before[-1]
        if last in "+-−±负負~–—/×.点" or last.isnumeric():
            return False
        if last.isascii() and (last.isalpha() or last == "_"):
            return False
        if last in ",至" and before[:-1].rstrip(" \t")[-1:].isnumeric():
            return False
    after = text[end:]
    if not after:
        return True
    # Chinese classifiers can be followed directly by a noun. ASCII unit
    # extensions, rates, powers and common compound measures are not boundaries.
    if re.match(r"[A-Za-z0-9_μ°%‰]|[ \t]*[/·]", after):
        return False
    return not any(
        compound.startswith(unit) and (unit + after).startswith(compound)
        for compound in _COMPOUNDS
        if len(compound) > len(unit)
    )


def quantity_literals(text: str, unit: str) -> tuple[Decimal, ...]:
    """Return unsigned literal quantities in order, retaining duplicates.

    Limits (code points): 16,384 text, 32 unit, 64 per numeric run, 128
    results. Reject over-limit input as a whole, never return a partial list.
    """
    if not isinstance(text, str) or not isinstance(unit, str):
        return ()
    if len(text) > _MAX_TEXT or len(unit) > _MAX_UNIT:
        return ()
    text = unicodedata.normalize("NFKC", text)
    unit = unicodedata.normalize("NFKC", unit).strip()
    if len(text) > _MAX_TEXT or len(unit) > _MAX_UNIT or not _UNIT.fullmatch(unit):
        return ()
    results = []
    for run in _RUN.finditer(text):
        if len(run[0]) > _MAX_NUMBER:
            return ()
        pos = run.end()
        # A unit may itself start with a magnitude marker, e.g. 千克.
        if unit[0] in "十百千万点" and text.startswith(unit, pos - 1):
            pos -= 1
        token = text[run.start() : pos]
        # Do not reinterpret a prefixed SI unit as a larger count of base units.
        if (
            token.endswith("千")
            and unit in ("克", "米", "瓦", "焦", "赫兹", "帕")
            and text.startswith(unit, pos)
        ):
            continue
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        if not text.startswith(unit, pos):
            continue
        if not _bounded(text, run.start(), pos + len(unit), unit):
            continue
        number = _parse(token)
        if number is not None:
            results.append(number)
            if len(results) > _MAX_MATCHES:
                return ()
    return tuple(results)


# Unambiguous written units only. A precision bound avoids a rounded equality.
_SCALES = (
    {"毫秒": 1, "秒": 1000, "分钟": 60000, "小时": 3600000},
    {"毫米": 1, "厘米": 10, "米": 1000, "公里": 1000000, "千米": 1000000},
    {"毫克": 1, "克": 1000, "千克": 1000000, "公斤": 1000000},
    {"毫升": 1, "升": 1000},
)


def comparable_literals(text: str, unit: str) -> tuple[Decimal, ...]:
    """Collect directly stated values. Never add counts, infer rates or round."""
    scale = next((s for s in _SCALES if unit in s), None)
    if scale is None:
        return quantity_literals(text, unit)
    values = []
    for other, factor in scale.items():
        for value in quantity_literals(text, other):
            if len(value.as_tuple().digits) > 15:
                return ()
            original = value * factor
            converted = original / scale[unit]
            if len(converted.as_tuple().digits) > 21 or converted * scale[unit] != original:
                return ()
            values.append(converted)
    return tuple(values)
