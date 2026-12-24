import json
from copy import deepcopy

import pytest

from scripts import eval4_expertqa as qa


def _record(*claims, key="sample", reviewer="alpha"):
    return {
        "question": key,
        "answers": {
            "gpt4": {
                "answer_string": "original",
                "annotator_id": reviewer,
                "claims": list(claims),
            }
        },
    }


def _claim(vote="Y", support="Complete", worth="Yes"):
    return {
        "claim_string": "original statement",
        "worthiness": worth,
        "correctness": "Definitely correct",
        "support": support,
        "autoais_label": vote,
        "evidence": ["citation\n\nbody"],
    }


def test_strict_disagreement_cannot_be_overruled_by_other_claims():
    item = _record(_claim(), _claim("Y", "Partial"), _claim("N", "Missing", "No"))
    x = qa._audit([item], [item])
    assert x["strict_answers"] == {"total": 1, "fp": 1}
    assert x["strict_claims"] == {"total": 2, "tp": 1, "fp": 1}
    assert x["accepted_by_support"] == {"Complete": 1, "Partial": 1}
    assert "alpha" not in json.dumps(x)


@pytest.mark.parametrize("scope", [[], [_claim(worth="No")], [_claim(worth=None)]])
def test_no_vacuous_success(scope):
    item = _record(*scope)
    x = qa._audit([item], [item])
    assert x["answers"].get("covered", 0) == 0
    assert not x.get("strict_answers")


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("evidence", ["new\n\ntext"], "different_snapshot"),
        ("support", "Partial", "different_support"),
        ("autoais_label", None, "missing_vote"),
    ],
)
def test_one_changed_claim_blocks_whole_answer(key, value, reason):
    item = _record(_claim(), _claim())
    copy = deepcopy(item)
    copy["answers"]["gpt4"]["claims"][0][key] = value
    x = qa._audit([item], [copy])
    assert x["alignment"][reason] == 1
    assert x["answers"]["incomplete"] == 1
    assert x["strict_claims"] == {"total": 1, "tp": 1}
    assert not x.get("strict_answers")


@pytest.mark.parametrize("value", [[], ["ref alone"], ["ref\n\n \n"], ["ref\n\ntext", "URL"]])
def test_missing_evidence_must_not_be_scored_as_inference(value):
    item = _record(dict(_claim("N", "Missing"), evidence=value))
    x = qa._audit([item], [item])
    assert x["published_mapping"]["tn"] == 1
    assert x["alignment"]["no_original_passage"] == 1
    assert not x.get("strict_claims")


def test_compare_partitions_and_original_text():
    originals = [_record(_claim(), key=k) for k in ("one", "two", "three")]
    paired = [_record(_claim(), key=k, reviewer="beta") for k in ("two", "one")]
    x = qa._audit(originals, paired)
    assert x["answers"]["paired_reviewer_groups"] == 1 and x["answers"]["missing"] == 1
    assert x["strict_answers"]["tp"] == 2
    for path in ("annotator_id", "claim_string", "answer_string", "correctness"):
        copy = deepcopy(paired)
        y = copy[0]["answers"]["gpt4"]
        (y if path in y else y["claims"][0])[path] = "changed"
        with pytest.raises(ValueError):
            qa._audit(originals, copy)
    with pytest.raises(ValueError):
        qa._audit(originals * 2, paired)


def test_support_and_factuality_are_separate():
    item = _record(dict(_claim("N"), correctness="Likely incorrect"))
    x = qa._audit([item], [item])
    assert x["correctness_given_complete"]["rated_incorrect"] == 1
    assert x["strict_claims"]["fn"] == 1


def test_reject_tampered_source_without_echo(tmp_path, capsys):
    for k in qa.FILES:
        (tmp_path / k).write_text("private", encoding="utf-8")
    assert qa.main([str(tmp_path)]) == 2
    out = capsys.readouterr()
    assert not out.out and "private" not in out.err and str(tmp_path) not in out.err
    with pytest.raises(ValueError):
        qa._unique([("x", 0), ("x", 1)])
