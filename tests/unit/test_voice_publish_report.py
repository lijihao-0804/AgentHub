"""Synthetic laboratory report. No provider requests or holdout packets."""

import json
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from scripts import voice_publish_report as release


def _base(tmp_path):
    measured = {"id": "synthetic", "outcome": "SUCCEEDED", "expected": "answer", "actual": "answer"}
    blind = {"id": "synthetic", "question": "示例问句", "expected": "answer", "listen": "听到回答"}
    a, b = {"verdict": "pass"}, {"verdict": "uncertain"}
    for filename, obj in (("measure", measured), ("blind", blind), ("judgeA", a), ("judgeB", b)):
        packet = [blind] if filename == "blind" else {"synthetic": obj}
        (tmp_path / f"{filename}.json").write_text(json.dumps(packet), encoding="utf8")
    evidence = digest([measured, blind, a, b])
    case = {"verdict": "uncertain", "evidence": evidence}
    return {
        "validated": {
            "ids": [digest("synthetic")],
            "rows_hash": digest([{"id": "synthetic", "question": "示例问句"}]),
        },
        "results": {"cases": {digest("synthetic"): case}},
    }


def test_both_independent_votes_and_original_measurement_are_bound(tmp_path):
    events = _base(tmp_path)
    scores, cases = release._evidence(tmp_path, events)
    assert list(scores) == list(cases) == ["synthetic"]
    assert cases["synthetic"]["verdict"] == "uncertain"
    assert "示例问句" not in str((scores, cases))
    events["results"]["cases"][digest("synthetic")]["verdict"] = "pass"
    with pytest.raises(ValueError):
        release._evidence(tmp_path, events)


@pytest.mark.parametrize("filename", ["blind", "measure", "judgeA", "judgeB"])
def test_tampered_grade_or_result_cannot_be_republished(tmp_path, filename):
    events = _base(tmp_path)
    file = tmp_path / f"{filename}.json"
    data = json.loads(file.read_text())
    if filename == "blind":
        data[0]["listen"] = "changed"
    else:
        data["synthetic"]["extra"] = True
    file.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError):
        release._evidence(tmp_path, events)


def test_mismatched_workspace_rejected_even_before_database_read():
    with pytest.raises(ValueError):
        release._platform(None, uuid4(), {}, {"workspace_id": str(uuid4())}, "a" * 64)


def test_exposure_alone_is_not_a_score(monkeypatch, tmp_path):
    monkeypatch.setattr(release, "audit", lambda *_: dict(sealed={}, exposed={}, validated={}))
    with pytest.raises(ValueError):
        release.publish(None, uuid4(), tmp_path, tmp_path, "a" * 64)
