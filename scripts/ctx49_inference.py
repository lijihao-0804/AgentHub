"""Offline NLI audit of a scoped read. Scores never become answers or grants."""

import math
from dataclasses import dataclass

from scripts.ctx43_budget import admit
from scripts.ctx43_trial import RESERVE
from scripts.ctx44_protocol import WINDOW
from scripts.ctx48_composition import _attempt, _clear

THRESHOLD = 0.80


@dataclass(frozen=True)
class Signal:
    # For analysis only, in the field order supplied by the trusted contract.
    positive: tuple[bool, ...]
    contrastive: tuple[bool, ...]


def _pairs(ctx):
    rows = []

    def collect(row):
        values = tuple(row[key] for key in ("object_id", "slot", "value", "text"))
        if not all(
            _clear(v) and len(v) <= n for v, n in zip(values, (80, 80, 160, 512), strict=True)
        ):
            return False
        target, slot, value, premise = values
        if slot not in premise:
            return False
        rows.append((row["id"], row["version"], target, slot, value, premise))
        return True

    if not _attempt(**ctx, contract="ordered-literals-v1", supports=collect):
        return None
    pairs = []
    for _, _, target, slot, value, premise in rows:
        for link in ("是", "不是"):
            hypothesis = f"{target}的{slot}{link}{value}。"
            messages = [
                {"role": "system", "content": hypothesis},
                {"role": "user", "content": premise},
            ]
            selected, _ = admit(messages, window=WINDOW, reserve=RESERVE)
            if selected != messages:
                return None
            pairs.append((premise, hypothesis))
    return tuple(rows), tuple(pairs)


def _valid(scores):
    return (
        type(scores) in (list, tuple)
        and len(scores) == 3
        and all(type(x) in (float, int) and 0 <= x <= 1 for x in scores)
        and math.isclose(sum(scores), 1.0, abs_tol=1e-5)
    )


def audit(*, local_score, scope, target, turn, records, visible, revoked, routes, check_access):
    """Score hypotheses locally, without disclosing record IDs or an execution capability.

    The callback takes ordered (premise, hypothesis) pairs. Its rows must contain
    probabilities in entailment, neutral, contradiction order. No score is emitted
    for incomplete, revoked or changed projections. Inference errors propagate so
    operators can count failures separately from semantic abstentions.
    """
    ctx = dict(
        scope=scope,
        target=target,
        turn=turn,
        records=records,
        visible=visible,
        revoked=revoked,
        routes=routes,
        check_access=check_access,
    )
    batch = _pairs(ctx)
    if batch is None or check_access() is not True:
        return None
    scores = local_score(batch[1])
    if (
        type(scores) not in (tuple, list)
        or len(scores) != len(batch[1])
        or not all(_valid(row) for row in scores)
    ):
        raise ValueError("Invalid local inference result")
    if _pairs(ctx) != batch:
        return None
    return Signal(
        positive=tuple(row[0] > max(row[1:]) for row in scores[::2]),
        contrastive=tuple(
            yes[0] >= THRESHOLD and no[2] >= THRESHOLD
            for yes, no in zip(scores[::2], scores[1::2], strict=True)
        ),
    )
