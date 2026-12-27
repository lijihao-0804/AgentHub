"""Synthetic cases only, including the production chain ranker."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from benchmarks.public_rag import chain_audit as audit


def _case(hops=2):
    return {
        "question": "quartz",
        "answerable": True,
        "question_decomposition": [{}] * hops,
        "paragraphs": [
            {
                "idx": i,
                "title": ("Mineral", "Blue Lake")[i] if i < 2 else str(i),
                "paragraph_text": "quartz names Blue Lake" if i == 0 else "sand",
                "is_supporting": i < hops,
            }
            for i in range(17)
        ],
    }


def test_baselines_match_and_candidate_gets_only_local_pool():
    bridge = audit.support._bridge()
    seen = []

    def fake(index, question):
        seen.append((question, tuple(index.lookup.values())))
        return list(index.lookup.values())

    for i, hops in enumerate((2, 3, 4)):
        case = _case(hops)
        row = audit._evaluate(case, i, bridge, fake)
        assert row["hops"] == hops
        reference = audit.support._evaluate(case, i, bridge)
        for name, scores in reference["arms"].items():
            for key, value in audit.support._quality(scores).items():
                assert row["arms"][name][key] == value
        chain = row["arms"]["chain"]
        assert chain["selected"] == chain["delivered"] == 4
        assert chain["precision"] == hops / 4
        assert chain["recall"] == 1
        assert chain["support_f1"] == 2 * hops / (4 + hops)
        assert chain["rank_us"] >= 0
    assert seen[0] == seen[1] == seen[2]
    assert seen[0][0] == "quartz" and len(seen[0][1]) == 17


def test_budget_and_ranking_failures_are_disjoint():
    bridge = audit.support._bridge()
    case = _case()
    case["paragraphs"][0]["paragraph_text"] = "甲" * 1400
    row = audit._evaluate(case, 0, bridge, lambda index, _: list(index.lookup.values()))
    score = row["arms"]["chain"]
    assert score["pre_bytes"] > 4000 >= score["bytes"]
    assert score["pre_complete"] == score["budget_loss"] == 1
    assert score["complete"] == score["ranking_miss"] == 0
    assert score["delivered"] == 3
    assert score["pre_recall"] == 1 and score["recall"] == 0.5
    assert score["pre_precision"] == 0.5 and score["precision"] == 1 / 3
    assert score["pre_support_f1"] == 2 / 3 and score["support_f1"] == 0.4
    empty = row["arms"]["bm25"]
    assert empty["ranking_miss"] == 1 and empty["budget_loss"] == 0
    assert empty["pre_bytes"] == empty["bytes"] == 2


@pytest.mark.parametrize("duplicate", [True, False])
def test_invalid_candidate_ranking_rejected(duplicate):
    bridge = audit.support._bridge()

    def fake(index, _):
        pool = list(index.lookup.values())
        return pool + [pool[0] if duplicate else bridge.Passage("0", "changed", "changed")]

    with pytest.raises(ValueError, match="Duplicate|altered"):
        audit._evaluate(_case(), 0, bridge, fake)


def test_paired_direction_clusters_and_aggregate_only():
    bridge = audit.support._bridge()
    rows = []
    for i, (hops, size) in enumerate(((2, 0), (3, 3), (4, 0))):

        def fake(index, _, n=size):
            return list(index.lookup.values())[:n]

        rows.append(dict(audit._evaluate(_case(hops), i, bridge, fake), group_id=i // 2))
    report = audit._summarize(rows, samples=40)
    paired = report["paired"]
    assert set(paired) == {"bridge_vs_bm25", "chain_vs_bm25", "chain_vs_bridge"}
    result = paired["chain_vs_bridge"]["complete"]
    assert result["wins"] == result["ties"] == result["losses"] == 1
    assert result["groups"] == 2 and result["inference_valid"]
    assert result["delta"] == 0 and result["ci95"] == [0, 0]
    assert paired["chain_vs_bm25"]["support_f1"]["delta"] == pytest.approx(-17 / 90)
    assert report == audit._summarize(rows, samples=40)
    assert "quartz" not in json.dumps(report, allow_nan=False)
    for name in audit.ARMS:
        arm = report[name]
        assert arm["ranking_miss"] + arm["budget_loss"] + arm["complete"] == 3
        assert arm["rank_us"]["p95"] >= arm["rank_us"]["p50"]
    single = audit._summarize(rows[:1], samples=4)
    assert not single["paired"]["chain_vs_bridge"]["complete"]["inference_valid"]


def test_real_chain_four_hops_and_shared_admission():
    bridge = audit.support._bridge()
    case = _case(4)
    case["paragraphs"][1]["paragraph_text"] = "mentions Green Ridge"
    case["paragraphs"][2].update(title="Green Ridge", paragraph_text="leads to Red Cliff")
    case["paragraphs"][3].update(title="Red Cliff", paragraph_text="granite")
    with (
        patch.object(audit, "rank_chains", wraps=audit.rank_chains) as rank,
        patch.object(bridge, "budget_context", wraps=bridge.budget_context) as admit,
    ):
        arms = audit._evaluate(case, 2, bridge)["arms"]
    rank.assert_called_once()
    question, index = rank.call_args.args
    assert question == "quartz" and isinstance(index, bridge.LocalIndex)
    assert rank.call_args.kwargs == {"limit": 4, "max_hops": 4, "max_bytes": 4000}
    assert [call.args[2] for call in admit.call_args_list] == [4000] * 3
    assert arms["bm25"]["recall"] == 0.25
    assert arms["bridge"]["recall"] == 0.5
    assert arms["chain"]["support_em"] == 1
    assert arms["chain"]["pre_bytes"] == arms["chain"]["bytes"] <= 4000

    case["paragraphs"][0]["paragraph_text"] += " 甲" * 1100
    arms = audit._evaluate(case, 0, bridge)["arms"]
    assert arms["bm25"]["pre_bytes"] > 4000
    assert arms["chain"]["selected"] == 0
    assert arms["chain"]["ranking_miss"] == 1 and arms["chain"]["budget_loss"] == 0


def test_reject_wrong_source():
    with pytest.raises(ValueError, match="unmodified"):
        audit.run(Path(__file__))
