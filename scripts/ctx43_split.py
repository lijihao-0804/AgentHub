"""Cross-split gate for CTX43. No dataset I/O, logging or access to labels.

Source and trajectory must be stable parent IDs across revisions and slices.
Lineage is caller-attested. New aliases or substantial paraphrases can evade
this lexical check. Digit masking can flag distinct numerical instances of the
same wording. Freeze thresholds before exposure, using synthetic controls.
"""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

_LINEAGE = {"source", "revision", "trajectory"}
_NUMBERED = re.compile(r"[a-z]*\d+[a-z\d]*")


def _key(value: object, index: str) -> str:
    if type(value) is not str:
        raise ValueError(index)
    folded = unicodedata.normalize("NFKC", value).casefold().strip()
    if not folded or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in folded):
        raise ValueError(index)
    return folded


def _grams(lines: tuple[str, ...], target: str) -> Counter[str]:
    """Equal mass per event. No bigrams span two events or depend on their order."""
    bag = Counter()
    for line in lines:
        text = _NUMBERED.sub("#", line.replace(target, "#"))
        text = "".join(c for c in text if c.isalnum() or c == "#")
        padded = "^" + text + "$"
        n = len(padded) - 1
        for i in range(n):
            bag[padded[i : i + 2]] += 1 / n
    return bag


def _dice(left: Counter[str], right: Counter[str]) -> float:
    # Fractional event weights can push an exact threshold one ulp below the cutoff.
    return round(2 * (left & right).total() / (left.total() + right.total()), 12)


@dataclass(frozen=True)
class _Row:
    family: str
    source: str
    trajectory: str
    text: tuple[str, ...]
    history: Counter[str]
    question: Counter[str]

    def overlaps(self, other: "_Row") -> bool:
        if (
            self.family == other.family
            or self.source == other.source
            or self.trajectory == other.trajectory
            or self.text == other.text
        ):
            return True
        history = _dice(self.history, other.history)
        return history >= 0.90 or (history >= 0.80 and _dice(self.question, other.question) >= 0.70)


def _rows(cases: list[dict], lineage: list[dict], split: str) -> list[_Row]:
    if type(cases) is not list or not cases or type(lineage) is not list:
        raise ValueError(split)
    if len(cases) != len(lineage):
        raise ValueError(f"{split}[{min(len(cases), len(lineage))}]")
    rows = []
    for i, (case, origin) in enumerate(zip(cases, lineage, strict=True)):
        index = f"{split}[{i}]"
        if type(case) is not dict or type(origin) is not dict or origin.keys() != _LINEAGE:
            raise ValueError(index)
        _key(origin["revision"], index)  # Required provenance, never a separation key.
        target = _key(case.get("object"), index)
        question = _key(case.get("question"), index)
        events = case.get("events")
        if type(events) is not list or not events or any(type(e) is not dict for e in events):
            raise ValueError(index)
        lines = tuple(_key(e.get("text"), index) for e in events)
        rows.append(
            _Row(
                _key(case.get("family"), index),
                _key(origin["source"], index),
                _key(origin["trajectory"], index),
                (question, *lines),
                _grams(lines, target),
                _grams((question,), target),
            )
        )
    return rows


def check_split(
    dev: list[dict], held: list[dict], *, dev_lineage: list[dict], held_lineage: list[dict]
) -> None:
    """Return None or raise ValueError with only zero-based split indices.

    Compare across splits only. Use ctx43_cases.validate_cases for within-split
    pair/schema checks. Reject normalized history Dice >= .90 independently of
    the question, or >= .80 with question Dice >= .70. Identical question
    templates, action types, domains and revision numbers alone do not collide.
    """
    left = _rows(dev, dev_lineage, "dev")
    right = _rows(held, held_lineage, "held")
    for i, a in enumerate(left):
        for j, b in enumerate(right):
            if a.overlaps(b):
                raise ValueError(f"dev[{i}] held[{j}]")
