import json

import pytest

from scripts import ctx45_format_controls as controls


def test_matrix_is_deterministic_and_aggregate_only():
    expected = dict(domains=5, equivalent=350, invalid=955, semantic=155, checked=1460)
    assert controls.self_check() == controls.self_check() == expected


@pytest.mark.parametrize(
    "fault",
    [
        "order",
        "unquoted",
        "duplicate",
        "escaped_duplicate",
        "null",
        "illegal_refs",
        "wrong_value",
        "forbidden",
        "invisible",
    ],
)
def test_detects_scorer_regression(monkeypatch, fault):
    original = controls.ctx43_score.score

    def broken(gold, reply, visible):
        result = original(gold, reply, visible)
        try:
            obj = json.loads(reply)
        except ValueError:
            return result
        if not isinstance(obj, dict):
            return result
        if fault == "order" and obj.get("refs") == ["e3", "e1"]:
            result["passed"] = False
        elif fault == "unquoted" and type(obj.get("value")) is float:
            result["passed"] = True
        elif fault == "duplicate" and reply.count('"value"') == 2:
            result["passed"] = True
        elif fault == "escaped_duplicate" and r"v\u0061lue" in reply:
            result["passed"] = True
        elif fault == "null" and "value" in obj and obj["value"] is None:
            result["passed"] = True
        elif fault == "illegal_refs" and obj.get("refs") == ["e01"]:
            result["valid"] = True
        elif fault == "wrong_value" and result["valid"] and not result["value"]:
            result["passed"] = True
        elif fault == "forbidden":
            result["forbidden"] = False
        elif fault == "invisible" and obj.get("refs") == ["e6"]:
            result["grounded"] = True
        return result

    monkeypatch.setattr(controls.ctx43_score, "score", broken)
    with pytest.raises(AssertionError, match=f"/{fault}$"):
        controls.self_check()
