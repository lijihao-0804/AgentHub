import json

import pytest

from scripts import eval42_gold as gold


@pytest.fixture(scope="module")
def rows():
    return gold.load_gold()


def test_reviewed_communication_and_rag_are_only_ai_dev_exercises(rows):
    assert len(rows) == 48
    assert len([r for r in rows if r["label"] == "PASS"]) == 22
    assert len([r for r in rows if r.get("answerable") is False]) == 6
    assert len([r for r in rows if len(r.get("evidence_sets", [])) > 1]) == 3
    packet = gold.blind(rows)
    assert packet["split"] == "DEV"
    assert len(packet["cases"]) == 48
    for case in packet["cases"]:
        assert set(case) == {"case", "prompt", "answer", "sources"}
        assert len(case["case"]) == 64
    assert packet == gold.blind(list(reversed(rows)))
    assert not any("HOLDOUT" in text for text in (json.dumps(rows), json.dumps(packet)))


def test_scoring_never_drops_missing_or_abstained_predictions(rows):
    votes = [dict(case=gold._question(r)["case"], verdict=r["label"]) for r in rows]
    report = dict(version=gold.VERSION, predictions=votes)
    scores = gold.score(rows, report)
    assert scores["overall"]["accuracy"] == 1
    assert scores["slices"]["insufficient"]["correct"] == 6
    for key in ("PASS", "REJECT"):
        next(v for v in votes if v["verdict"] == key)["verdict"] = "ABSTAIN"
    votes[:] = [v for v in votes if v["verdict"] == "ABSTAIN"]
    stats = gold.score(rows, report)["overall"]
    assert stats["accuracy"] == 0 and stats["abstained"] == 2 and stats["missing"] == 46
    votes[:] = [
        dict(case=gold._question(r)["case"], verdict="REJECT" if r["label"] == "PASS" else "PASS")
        for r in rows
    ]
    stats = gold.score(rows, report)["overall"]
    assert stats["false_reject"] == 22 and stats["false_accept"] == 26


def test_label_leakage_duplicate_ids_and_replays_rejected(rows):
    q = gold.blind(rows)["cases"][0]
    pred = dict(case=q["case"], verdict="REJECT")
    for bad in (
        [pred, pred],
        [dict(pred, case="other")],
        [dict(pred, verdict=True)],
        [dict(pred, reference="gold")],
    ):
        with pytest.raises(ValueError):
            gold.score(rows, dict(version=gold.VERSION, predictions=bad))
    with pytest.raises(ValueError):
        gold.score(rows, dict(version="other", predictions=[]))
    with pytest.raises(ValueError):
        json.loads('{"verdict":"PASS","verdict":"REJECT"}', object_pairs_hook=gold._unique)


def test_existing_text_change_invalidates_review(monkeypatch):
    samples = gold.prediction_samples()
    samples[0]["answer"] += " unrelated commitment"
    monkeypatch.setattr(gold, "prediction_samples", lambda: samples)
    with pytest.raises(ValueError, match="changed"):
        gold.load_gold()


@pytest.mark.parametrize(
    "groups", [[], [[True]], [[1, 2], [1]], [[1], [1]], [[0]], [[3]], [[1, 1]]]
)
def test_bad_proof_set_is_not_an_alternative(groups):
    with pytest.raises(ValueError):
        gold._validate_alternatives(dict(sources=["A", "B"], evidence_sets=groups, answerable=True))
