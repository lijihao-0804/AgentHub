import pytest

from scripts.ctx43_cases import validate_cases
from scripts.ctx43_panel import audit, development, digest, exercise


def test_reviewed_corpus_and_injected_mistakes():
    cases = development()
    assert len(cases) >= 20 and len({c["domain"] for c in cases}) >= 5
    before = digest(cases)
    results = audit(cases)
    assert results["controls"]["equivalent"] > len(cases)
    assert min(results["detected"].values()) > 0
    assert all(v == len(cases) for v in exercise(cases).values())
    assert digest(cases) == before


def test_changes_to_unrelated_events_reject_the_pair():
    cases = development()
    a, b = cases[:2]
    assert a["family"] == b["family"]
    for left, right in zip(a["events"], b["events"], strict=True):
        if left == right:
            left["text"] = "另一项信息被修改。"
            break
    with pytest.raises(ValueError):
        validate_cases(cases)
