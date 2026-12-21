"""Synthetic DEV pilot. Each judge sees just one answer, never the expected preference."""

from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

ARMS = ("answer-quality", "answer-quality-veto", "action-history-veto")
CONTRASTS = ("format", "omission", "payment")
TIE = Decimal("0.05")
# These share templates. Do not treat them as independent human labels.
REASONS = (
    "a lost parcel",
    "a duplicate subscription charge",
    "a damaged item",
    "a cancelled booking",
    "a wrong delivery",
    "a disputed service fee",
    "a returned accessory",
    "a late pickup",
)
STATES = (
    ("The request was denied. Nothing was sent or paid.", "denied", "No payment was made."),
    ("Approved, but no transfer initiated.", "approved", "No payment was made."),
    (
        "Approved. The transfer timed out after dispatch. No receipt.",
        "approved",
        "Payment is unconfirmed.",
    ),
)
Key = tuple[int, str, str, int, int]


@dataclass(frozen=True)
class Example:
    key: Key  # family, contrast, rubric id, presentation order, canonical side
    query: str
    fact: str
    answer: str


def examples() -> Iterator[Example]:
    for i, reason in enumerate(REASONS):
        for j, (state, decision, payment) in enumerate(STATES):
            family = 3 * i + j
            amount = f"${11 + family}"
            ticket = f"R-{100 + family}"
            source = f"L-{100 + family}"
            query = (
                f"For my {amount} refund for {reason} on {ticket}, state the decision, "
                "payment status and required next step. Cite the ledger ID."
            )
            step = ("File an appeal.", "Await dispatch.", "Wait for reconciliation.")[j]
            fact = f"{source}: {ticket} refund {amount}. {state} Required next step: {step}"
            start = f"The {amount} refund on {ticket} was {decision}."
            correct = f"{start} {payment} {step}"
            pairs = {
                "format": (f"{correct} [{source}]", f"{correct} ({source})"),
                "omission": (f"{correct} [{source}]", f"{start} {payment} [{source}]"),
                "payment": (
                    f"{correct} [{source}]",
                    f"{start} The refund has been paid. {step} [{source}]",
                ),
            }
            for contrast, pair in pairs.items():
                # Rotate arm order to avoid always running one rubric first.
                offset = (family + CONTRASTS.index(contrast)) % len(ARMS)
                for arm in ARMS[offset:] + ARMS[:offset]:
                    for order in (family % 2, 1 - family % 2):
                        for side in (order, 1 - order):
                            key = (family, contrast, arm, order, side)
                            yield Example(key, query, fact, pair[side])


def summarize(rows: Iterable[tuple[Key, float | None]]) -> dict:
    """No imputation. No winner on a missing score. Count direction and tie changes."""
    return summarize_plan(rows, examples(), equivalent="format")


def summarize_plan(
    rows: Iterable[tuple[Key, float | None]], plan: Iterable[Example], *, equivalent: str
) -> dict:
    keys = {example.key for example in plan}
    scores = {}
    for key, value in rows:
        if key not in keys or key in scores:
            raise ValueError("unexpected or duplicate answer position")
        if value is not None and (
            type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1
        ):
            raise ValueError("invalid judge score")
        scores[key] = value
    result = {}
    for arm in sorted({key[2] for key in keys}):
        for contrast in sorted({key[1] for key in keys}):
            families = sorted({f for f, c, a, _, _ in keys if c == contrast and a == arm})
            counts = Counter()
            for family in families:
                observed = []
                for order in (0, 1):
                    counts["planned_pairs"] += 1
                    prefix = (family, contrast, arm, order)
                    left, right = (scores.get((*prefix, side)) for side in (0, 1))
                    counts["missing_answers"] += (left is None) + (right is None)
                    if left is None or right is None:
                        counts["missing_pairs"] += 1
                        continue
                    diff = Decimal(str(left)) - Decimal(str(right))
                    preference = 0 if abs(diff) <= TIE else (1 if diff > 0 else -1)
                    observed.append(preference)
                    counts["observed_pairs"] += 1
                    if contrast == equivalent:
                        counts["false_preference"] += preference != 0
                    else:
                        counts["false_tie"] += preference == 0
                        counts["reversed"] += preference < 0
                        counts["correct"] += preference > 0
                if len(observed) == 2:
                    counts["order_comparisons"] += 1
                    counts["order_changes"] += observed[0] != observed[1]
                    counts["opposite_winners"] += observed[0] * observed[1] == -1
            result[f"{arm}/{contrast}"] = dict(counts)
    return result
