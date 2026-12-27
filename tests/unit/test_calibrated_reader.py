import pytest

from benchmarks.public_rag.calibrated_reader import assess

VISIBLE = {"P00": "9", "P02": "7", "P03": "8"}
GOOD = '{"answer":"乙","support":["P02","P00"]}'


def mark(raw, visible=VISIBLE, missing=False, calibrated=True):
    return assess(
        raw,
        visible,
        set() if missing else {"9", "7"},
        "" if missing else "乙",
        zh=True,
        calibrated=calibrated,
    )


def test_delivery_is_not_attribution_and_both_formats_use_the_same_standard():
    result = mark(GOOD)
    assert result["joint"] and not result["missing"] and result["complete"]
    old = '{"unanswerable":false,"answer":"乙","cited_chunk_ids":["P00","P02"]}'
    assert mark(old, calibrated=False) == result
    assert not mark(old)["valid"] and not mark(GOOD, calibrated=False)["valid"]
    for cite, code in [('["P00"]', "omitted"), ('["P00","P02","P03"]', "extra")]:
        attempt = mark('{"answer":"乙","support":' + cite + "}")
        assert attempt[code] and attempt["answer_em"] and not attempt["joint"]
    assert not mark(GOOD.replace("乙", "甲"))["joint"]


@pytest.mark.parametrize("cause", ["link", "value", "conflict"])
def test_missing_reason_never_counts_as_an_answer(cause):
    raw = '{"missing":"' + cause + '"}'
    for visible, missing, refused in [
        (VISIBLE, True, False),
        (VISIBLE, False, True),
        ({}, False, False),
    ]:
        r = mark(raw, visible, missing)
        assert r["abstained"] and r["valid"] and not r["joint"] and r["reason"] == cause
        assert r["false_refusal"] == refused
    assert mark(GOOD, missing=True)["unsupported"]
    assert mark('{"answer":"乙","support":["P00"]}', {"P00": "9"})["unsupported"]


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "[]",
        "null",
        '{"answer":"乙","answer":"乙","support":["P00"]}',
        '{"answer":"乙","support":["P00","P00"]}',
        '{"missing":"value","support":[]}',
        '{"missing":"uncertain"}',
        '{"missing":"link","answer":"乙"}',
        '{"answer":"乙","support":["P01"]}',
        '{"answer":"乙","support":[]}',
        '{"answer":" ","support":["P02"]}',
        '{"answer":NaN,"support":["P02"]}',
    ],
)
def test_unusable_rows_are_not_recast_as_refusals(raw):
    result = mark(raw, missing=True)
    assert not any(result[k] for k in ("valid", "joint", "abstained", "unsupported"))


def test_reject_inconsistent_references_and_failed_legacy_abstention():
    with pytest.raises(ValueError):
        mark(GOOD, {"P00": "7", "P01": "7"})
    with pytest.raises(ValueError):
        assess(GOOD, VISIBLE, set(), "乙", zh=True, calibrated=True)
    raw = '{"unanswerable":true,"answer":"","cited_chunk_ids":["P00"]}'
    assert not mark(raw, calibrated=False, missing=True)["valid"]
