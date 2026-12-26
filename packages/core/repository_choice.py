"""Small, offline pairwise ranker for interview evidence, never repository access."""

from functools import cache
from math import exp, log, sumprod
from typing import Literal, NamedTuple


class Evidence(NamedTuple):
    recent: int
    commits: int
    prs: int
    tests: int


class Selection(NamedTuple):
    index: int | None
    reason: Literal["evidence", "ambiguous", "insufficient"]


# Synthetic preferences, with the preferred profile on the left. The objective
# is finding checkable changes and tests, not measuring a developer's ability.
# Vary activity independently. A well documented older change can be better
# interview material than frequent pushes with no review or test evidence.
_PREFERENCES = (
    ((3, 1, 0, 0), (0, 1, 0, 0)),
    ((3, 2, 1, 0), (1, 2, 1, 0)),
    ((2, 3, 0, 0), (2, 1, 0, 0)),
    ((1, 2, 1, 0), (1, 0, 1, 0)),
    ((2, 3, 0, 1), (3, 1, 0, 1)),
    ((2, 2, 1, 0), (2, 2, 0, 0)),
    ((2, 2, 0, 1), (2, 2, 0, 0)),
    ((1, 2, 2, 0), (3, 3, 0, 0)),
    ((1, 2, 0, 2), (3, 3, 0, 0)),
    ((2, 2, 1, 1), (2, 3, 0, 1)),
    ((2, 2, 1, 1), (2, 3, 1, 0)),
    ((0, 2, 1, 1), (3, 1, 0, 0)),
)


@cache
def _fit() -> tuple[float, ...]:
    """Fit a regularized Bradley-Terry model once, solely on the fixed pairs."""
    pairs = [tuple(a - b for a, b in zip(x, y, strict=True)) for x, y in _PREFERENCES]
    weights = (0.0,) * len(Evidence._fields)
    for _ in range(96):
        residuals = [1 / (1 + exp(sumprod(weights, delta))) for delta in pairs]
        weights = tuple(
            w + 0.1 * (sumprod(residuals, column) - w)
            for w, column in zip(weights, zip(*pairs, strict=True), strict=True)
        )
    return weights


def select_repository(profiles: tuple[Evidence, ...]) -> Selection:
    """Return a position only. An ordering or a candidate code is never a feature."""
    if not profiles:
        return Selection(None, "insufficient")
    scores = [sumprod(_fit(), row) for row in profiles]
    best = max(scores)
    # Require at least 2:1 model odds over the runner-up. This is an abstention
    # policy, not a calibrated probability of a good interview.
    if sum(best - score < log(2) for score in scores) != 1:
        return Selection(None, "ambiguous")
    return Selection(scores.index(best), "evidence")
