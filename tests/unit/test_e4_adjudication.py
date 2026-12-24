import pytest

from packages.evaluation.adjudication import review


@pytest.mark.parametrize("second", ["PASS", "FAIL", "UNKNOWN"])
def test_missing_read_stays_unknown(second):
    t = {"answer": "完成", "evidence": {"logs": "started"}}
    assert review(t, frozenset({"receipt"}), "PASS", second, arbiter="PASS") == (
        "UNKNOWN",
        "MISSING_EVIDENCE",
    )


def test_no_self_certification():
    t = {"answer": "完成", "evidence": {"receipt": "ended"}}
    r = frozenset({"receipt"})
    assert review(t, r, "PASS", "FAIL") == ("UNKNOWN", "REVIEW_NEEDED")
    assert review(t, r, "PASS", "FAIL", arbiter="UNKNOWN")[0] == "UNKNOWN"
    assert review(t, r, "PASS", "FAIL", arbiter="FAIL")[0] == "FAIL"
    assert review(t, r, "FAIL", "FAIL", arbiter="PASS")[0] == "FAIL"
    t["answer"] = "1秒=2毫秒"
    assert review(t, r, "PASS", "PASS")[0] == "FAIL"
