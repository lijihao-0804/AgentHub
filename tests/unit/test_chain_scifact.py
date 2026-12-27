"""Offline synthetic SciFact checks. No dataset required."""

import json
from unittest.mock import patch

import pytest

from benchmarks.public_rag import chain_scifact as sci
from benchmarks.public_rag.data import SourceDocument


def test_only_allowlisted_queries_decoded():
    allowed = b'{"_id":"1","text":"question"}'
    skipped = b'{"_id":"2","text":INVALID}'
    assert sci._questions([skipped, allowed], {"1"}) == {"1": "question"}
    with pytest.raises(ValueError, match="Incomplete"):
        sci._questions([skipped], {"1"})
    with pytest.raises(ValueError, match="duplicate"):
        sci._questions([allowed, allowed], {"1"})


def test_real_rankers_and_mutually_exclusive_failures():
    bridge = sci.support._bridge()
    pool = [
        bridge.Passage("a", "Mineral", "quartz mentions Blue Lake"),
        bridge.Passage("b", "Blue Lake", "sand"),
    ]
    large = [bridge.Passage("c", "quartz", "甲" * 1400)]
    with patch.object(bridge, "budget_context", wraps=bridge.budget_context) as admit:
        rows = [
            sci._evaluate("quartz", pool, {"a", "b"}, 0, 0, bridge),
            sci._evaluate("quartz", pool, {"absent"}, 1, 1, bridge),
            sci._evaluate("quartz", large, {"c"}, 2, 2, bridge),
            sci._evaluate("quartz", [], {"a"}, 3, 0, bridge),
        ]
    assert [call.args[2] for call in admit.call_args_list] == [4000] * 12
    report = sci._summary(rows, samples=20)
    assert report["positives"] == 5 and report["pool_hits"] == 3
    assert report["pool_miss"] == 2
    assert report["bm25"]["ranking_miss"] == 1
    assert report["bm25"]["budget_loss"] == 1
    assert report["bridge"]["complete"] == report["chain"]["complete"] == 1
    assert report["chain"]["budget_loss"] == 0
    assert report["chain"]["ranking_miss"] == 1
    for name in sci.audit.ARMS:
        arm = report[name]
        assert arm["ranking_miss"] + arm["budget_loss"] + arm["complete"] == 2
    assert report["paired"]["chain_vs_bm25"]["complete"]["groups"] == 3
    assert "quartz" not in json.dumps(report)


def test_no_gold_injection_or_output_identifiers(monkeypatch):
    docs = {str(i): SourceDocument(str(i), "quartz", "sand") for i in range(20)}
    docs["hidden"] = SourceDocument("hidden", "unrelated", "other")
    monkeypatch.setattr(
        sci, "_load", lambda: (docs, {"claim-id": "quartz"}, {"claim-id": {"hidden": 1}})
    )
    result = sci.run()
    assert result["all"]["pool_sizes"] == {"20": 1}
    assert result["all"]["pool_hits"] == 0
    assert result["all"]["pool_miss"] == 1
    assert all(key not in json.dumps(result) for key in ("claim-id", "hidden", "quartz"))
