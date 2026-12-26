"""Local read-only support measurements. Scores are not evidence or capabilities."""

import re
import unicodedata
from dataclasses import dataclass

from scripts.ctx48_composition import _literal
from scripts.ctx49_clauses import _MODAL
from scripts.ctx49_inference import THRESHOLD, _pairs, _valid

STRONG = 0.95
# These add no facts. They only veto a score when the source does not
# delimit an exact current assignment, including a number followed by a unit.
_UNSETTLED = re.compile(
    r"可能|大概|待定|此前|作废|备查|若|才|至多|拟|看来|准备|调整前|未来|一旦|打算|"
    r"曾经|之前|明年|下[周月年期次]|示意|约为|不再|[?？<>≤≥≈~]|"
    r"(?i:\b(?:if|pending|was|draft|may|will|not|except|previous|cancelled)\b)"
)
_OTHER = re.compile(r"(?i)(?<![a-z0-9])(?=[a-z\d_-]*\d)[a-z][a-z\d_-]*")
_END = re.compile(r"^\s*[”」』\"']?\s*(?:$|[。；，,;]|[.](?!\d))")


@dataclass(frozen=True)
class Signals:
    # Aggregators consume flags only, never record text, scores or identities.
    argmax: tuple[bool, ...]
    contrast: tuple[bool, ...]
    bounded: tuple[bool, ...]
    strict: tuple[bool, ...]


def _bounded(row):
    _, _, obj, key, value, text = row
    if not all(text.count(token) == 1 for token in (obj, key, value)):
        return False
    start, field, pos = (text.index(token) for token in (obj, key, value))
    if not (start + len(obj) <= field and field + len(key) <= pos and _literal(obj, text)):
        return False
    if not _END.match(text[pos + len(value) :]):
        return False
    # Normalize for rejection only. Never normalize a near miss into a match.
    frame = unicodedata.normalize(
        "NFKC", text[:start] + " " + text[start + len(obj) : pos] + " " + text[pos + len(value) :]
    )
    if _MODAL.search(frame) or _UNSETTLED.search(frame) or _OTHER.search(frame):
        return False
    # A larger quantity, quoted range or a negative sign is not literal equality.
    gap = text[field + len(key) : pos].rstrip(" “「『\"'")
    return not re.search(r"[\d+.﹣−－\-至到]$", gap)


def observe(*, local_score, **ctx):
    """Check local NLI in both directions on the same scoped, budgeted read.

    None means no eligible projection. The caller must retain its denominator.
    An inference fault raises instead of turning into a clean rejection.
    """
    before = _pairs(ctx)
    if before is None or ctx["check_access"]() is not True:
        return None
    rows, pairs = before
    if any(not _literal(row[2], row[5]) for row in rows):
        return None
    raw = local_score(pairs)
    if (
        type(raw) not in (list, tuple)
        or len(raw) != len(pairs)
        or not all(_valid(scores) for scores in raw)
    ):
        raise ValueError("Invalid inference scores")
    yes = tuple(tuple(entry) for entry in raw[::2])
    no = tuple(tuple(entry) for entry in raw[1::2])
    if _pairs(ctx) != before:
        return None
    margin = tuple(min(p[0], n[2]) for p, n in zip(yes, no, strict=True))
    safe = tuple(map(_bounded, rows))
    signal = Signals(
        tuple(p[0] > max(p[1:]) for p in yes),
        tuple(m >= THRESHOLD for m in margin),
        tuple(ok and m >= THRESHOLD for ok, m in zip(safe, margin, strict=True)),
        tuple(ok and m >= STRONG for ok, m in zip(safe, margin, strict=True)),
    )
    return signal if ctx["check_access"]() is True else None
