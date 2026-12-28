"""Fit a two-record support ranker using disclosed development labels only.

Labels are local passage aliases, never entity names, answers or case identifiers.
A missing gold source is encoded by its absence from the visible set. A row with
only one or zero visible sources contributes negative pairs only.
"""

from collections.abc import Iterable

from benchmarks.public_rag.support_margin import Reading, SupportMargin, vectors


def fit_support(
    development: Iterable[tuple[Reading, frozenset[str]]],
    *,
    floor: float,
    gap: float,
) -> SupportMargin:
    """No data access here. The caller must separate development from evaluation."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    features = []
    labels = []
    for reading, targets in development:
        if not isinstance(reading, Reading) or type(targets) is not frozenset or len(targets) > 2:
            raise ValueError("Expected the visible subset of two reference aliases")
        if not targets.issubset({k for k, _, _ in reading.records}):
            raise ValueError("Unknown support alias")
        for ids, vector in vectors(reading):
            features.append(vector)
            labels.append(set(ids) == targets)
    if len(set(labels)) != 2:
        raise ValueError("Both positive and negative development pairs are required")
    fitted = LogisticRegression(C=6, max_iter=500).fit(np.asarray(features), labels)
    if max(fitted.n_iter_) >= fitted.max_iter:
        raise ValueError("Support estimation did not converge")
    return SupportMargin(float(fitted.intercept_[0]), tuple(fitted.coef_[0].tolist()), floor, gap)
