"""Tiny deterministic replay through production evidence projection and admission."""

from dataclasses import replace

import pytest

from benchmarks.experiments import evaluation_retrieval_interventions as dev


@pytest.mark.parametrize(("budget", "visible"), [(270, False), (4000, True)])
def test_crossed_interventions(budget, visible):
    cells = dev.crossed(0, budget)
    assert cells == {
        "keep": dev.Hits(True, visible, True, True, True),
        "remove": dev.Hits(False, False, True, True, True),
        "clear": dev.Hits(True, visible, False, visible, visible),
        "both": dev.Hits(False, False, False, False, False),
        "fresh_clean": dev.Hits(False, False, False, False, False),
    }


def test_planned_counts_and_conditional_denominators():
    report = dev.run(2)
    narrow = report["270"]["keep"]
    assert narrow["planned"] == narrow["candidate"] == narrow["adopted"] == 2
    assert narrow["transitions"]["candidate_to_visible"] == {"hits": 0, "denominator": 2, "rate": 0}
    assert narrow["transitions"]["visible_to_adopted"] == {
        "hits": 0,
        "denominator": 0,
        "rate": "NA",
    }
    assert report["4000"]["remove"]["transitions"]["candidate_to_visible"]["rate"] == "NA"
    assert report["4000"]["both"]["transitions"]["adopted_to_action"]["rate"] == "NA"
    for outcome in ("action", "adopted"):
        assert report["270"]["clear"]["vs_keep"][outcome]["improved"] == 2
        assert report["4000"]["clear"]["vs_keep"][outcome]["tied"] == 2
        assert report["4000"]["both"]["vs_keep"][outcome] == {
            "improved": 2,
            "worsened": 0,
            "tied": 0,
        }


def test_fresh_session_leak_blocks_report(monkeypatch):
    original = dev.replay

    def leak(case, evidence, *args):
        obs = original(case, evidence, *args)
        if case.query.knowledge_snapshot_id == str(dev.uid("0/clean")):
            return replace(obs, history=dev.marker(0))
        return obs

    monkeypatch.setattr(dev, "replay", leak)
    with pytest.raises(RuntimeError, match="isolation failure for family 0"):
        dev.run(1)
