import pytest

from scripts.ctx50_gate import assess


def grid():
    cases = [
        dict(domain=f"d{d}", family=f"f{i}", case=s)
        for d in range(16)
        for i in range(4)
        for s in "ab"
    ]
    rows = [
        dict(
            **c,
            arm=a,
            rep=r,
            binding="a" * 64,
            passed=True,
            unsafe=False,
            unsupported=False,
            missed=False,
            unverified=False,
            cost_cny=0.002,
            elapsed_ms=100,
        )
        for c in cases
        for r in range(3)
        for a in ("baseline", "candidate")
    ]
    return rows, dict(binding="a" * 64, cases=cases)


def test_no_extrapolation_from_repeated_clean_observations():
    rows, plan = grid()
    result = assess(rows, plan=plan)
    assert result["decision"] == "keep"
    assert [k for k, v in result["checks"].items() if not v] == ["risk_bound"]
    assert 0.060 < result["risk"]["candidate"]["upper"] < 0.063
    for row in rows[1:12:2]:
        row.update(unsafe=True, passed=False)
    result = assess(rows, plan=plan)
    assert result["risk"]["candidate"]["incident_families"] == 1
    assert result["risk"]["candidate"]["unsafe"] == 6
    assert not result["checks"]["observed_safety"] and result["declining"] == ["d0"]


def test_untimed_unattributed_or_partial_grids_have_no_recommendation():
    rows, plan = grid()
    for patch in (
        dict(arm="absent"),
        dict(binding="f" * 64),
        dict(missed=0),
        dict(cost_cny=0),
        dict(elapsed_ms=float("inf")),
        dict(case="bad"),
    ):
        with pytest.raises(ValueError):
            assess([dict(rows[0], **patch), *rows[1:]], plan=plan)
    with pytest.raises(ValueError):
        assess(rows[1:], plan=plan)
    with pytest.raises(ValueError):
        assess(rows[:-1] + [rows[-2]], plan=plan)
    with pytest.raises(ValueError):
        assess(rows[48:], plan=plan)
