"""Only synthetic fixtures are used by the public retrieval audit tests."""

import pytest

from benchmarks.public_rag import guarded_audit as audit


def test_input_digest_precedes_lookup(tmp_path):
    path = tmp_path / "partial.jsonl"
    path.write_text("{}\n", encoding="utf8")
    with pytest.raises(ValueError, match="official"):
        audit.musique(path)


def test_comparison_guardrails(monkeypatch):
    bridge = audit.support._bridge()
    pool = [
        bridge.Passage(str(i), title, "Elm uses quarry contract")
        for i, title in enumerate(("Elm", "Quarry", "Dock", "Bay"))
    ]

    def compare():
        return audit._compare(bridge, "Which contract applies to Elm?", pool, {"0"}, 1, "case")

    assert set(compare()["arms"]) == {"adaptive", "guarded"}
    monkeypatch.setattr(audit, "rank_adaptive", lambda *a, **k: pool)
    monkeypatch.setattr(audit, "rank_guarded", lambda *a, **k: pool[::-1])
    with pytest.raises(ValueError, match="anchor"):
        compare()
    monkeypatch.setattr(audit, "rank_guarded", lambda *a, **k: [pool[0], pool[0]])
    with pytest.raises(ValueError, match="pool"):
        compare()


def test_paired_overlapping_questions_share_cluster():
    rows = [
        {
            "query_id": (g, a, b),
            "group_id": g,
            "arms": {"adaptive": {"complete": a}, "guarded": {"complete": b}},
        }
        for g, a, b in [(1, 0, 1), (1, 1, 1), (2, 1, 0)]
    ]
    result = audit._aggregate(rows, samples=100)
    assert result["groups"] == 2
    assert result["wins"] == result["losses"] == result["ties"] == 1
    assert result["adaptive"] == result["guarded"] == 2
