import json

import pytest

from scripts import eval41_controls as controls


def test_offline_report_is_not_release_authority(capsys):
    assert controls.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["split"] == "DEV"
    assert result["release_authorized"] is False
    assert result["design"]["cases"] >= 21
    assert result["views"]["pairs"] >= 210
    assert result["verifier"]["total"] >= 33
    assert result["verifier"]["expected_unknown"] > 0
    assert result["verifier"]["unexpected_unknown"] == 0
    assert "cases" not in result["verifier"]


@pytest.mark.parametrize("fault", ["lost_control", "misgrade", "conflict"])
def test_offline_controls_can_fail(monkeypatch, capsys, fault):
    expected = ("FAIL", "PASS") if fault == "lost_control" else ("FAIL", "PASS", "UNKNOWN")
    monkeypatch.setattr(
        controls,
        "self_check",
        lambda _: {
            "cases": [{"expected": label} for label in expected],
            "mismatches": int(fault == "misgrade"),
        },
    )
    monkeypatch.setattr(
        controls,
        "check_observability",
        lambda cases, root: {
            "turns": 5 * len(cases),
            "case_pairs": 210,
            "full": {"conflicts": int(fault == "conflict")},
            "current": {"conflicts": 0},
        },
    )
    assert controls.main() == 1
    assert not all(json.loads(capsys.readouterr().out)["checks"].values())
