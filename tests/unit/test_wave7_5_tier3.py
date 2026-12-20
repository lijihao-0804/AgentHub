from __future__ import annotations

import pytest

from benchmarks.experiments.e4_rag_e2e.tier3_router import fit_tier3_route


def _row(**extra):
    ranked = [
        {"rerank_score": 1 - i * 0.01, "document_id": str(i), "body": f"alpha beta passage {i}"}
        for i in range(12)
    ]
    return {"question": "alpha beta", "ranked_passages": ranked, "route_delta": 1.0, **extra}


def test_route_fit_uses_only_visible_fields():
    result = fit_tier3_route([_row(), _row(route_delta=0.0)])
    assert result["paid_runs_performed"] == 0
    assert result["feature_names"]


@pytest.mark.parametrize("key", ["hop", "hop_count", "gold", "answer"])
def test_hop_or_gold_fields_are_rejected(key):
    with pytest.raises(ValueError, match="retrieval-visible"):
        fit_tier3_route([_row(**{key: 2})])
