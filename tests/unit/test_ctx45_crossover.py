import json

import pytest

from scripts.ctx45_crossover import summarize


def _group(bits="1001", ordinal=1234567, rep=0):
    return [
        dict(
            ordinal=ordinal,
            rep=rep,
            arm=arm,
            passed=bit == "1",
            action_ok=True,
            valid=True,
            over_refusal=False,
            unsupported_answer=False,
            elapsed_ms=cost * 2,
            cost_cny=cost / 10,
            input_tokens=cost * 10,
        )
        for arm, bit, cost in zip(
            ("state", "prompt", "linked", "witness"), bits, (1, 3, 4, 8), strict=True
        )
    ]


def test_factor_effects_and_costs():
    rows = _group()
    rows[1].update(valid=False, action_ok=False)
    rows[2].update(over_refusal=True, action_ok=False)
    result = summarize(rows)
    assert result["pairs"] == 1
    assert result["arms"]["linked"]["counts"]["over_refusal"] == 1
    assert result["arms"]["prompt"]["rates"]["invalid"] == 1
    assert result["arms"]["prompt"]["cost_per_pass_cny"] is None
    contrasts = result["contrasts"]
    for name, delta in (
        ("prompt_on_state", -1),
        ("prompt_on_linked", 1),
        ("selection_on_original", -1),
        ("selection_on_focused", 1),
    ):
        contrast = contrasts[name]
        assert contrast["rescued"] - contrast["lost"] == delta
        assert contrast["changes"]["passed"]["delta"] == delta
    assert contrasts["prompt_on_linked"]["changes"]["over_refusal"]["true_to_false"] == 1
    assert contrasts["selection_on_focused"]["changes"]["invalid"]["true_to_false"] == 1
    assert contrasts["prompt_on_state"]["mean_delta"]["cost_cny"] == pytest.approx(0.2)
    assert result["interaction"] == pytest.approx(
        dict(
            passed=2,
            action_ok=2,
            invalid=-1,
            valid=1,
            over_refusal=-1,
            unsupported_answer=0,
            cost_cny=0.2,
            elapsed_ms=4,
            input_tokens=20,
        )
    )


def test_matched_reversals_no_identifiers_or_extra_fields():
    rows = _group("1010") + _group("0101", rep=1) + _group("1111", ordinal=7654321)
    rows[1].update(unsupported_answer=True, action_ok=False, private="secret")
    report = summarize(rows)
    assert report == summarize(rows[::2] + rows[1::2][::-1])
    assert report["pairs"] == 3
    prompt = report["arms"]["prompt"]
    assert prompt["accuracy"] == 2 / 3
    assert prompt["totals"]["input_tokens"] == 90
    assert prompt["means"]["elapsed_ms"] == 6
    assert prompt["cost_per_pass_cny"] == pytest.approx(0.45)
    contrast = report["contrasts"]["prompt_on_state"]
    assert contrast["rescued"] == contrast["lost"] == 1
    assert contrast["changes"]["unsupported_answer"]["delta"] == 1 / 3
    assert report["interaction"]["passed"] == 0
    output = json.dumps(report, allow_nan=False)
    assert all(x not in output for x in ("ordinal", "1234567", "7654321", "secret"))


@pytest.mark.parametrize(
    "rows",
    [
        [],
        _group()[:-1],
        _group() + _group()[:1],
        _group()[:3] + _group(rep=1)[3:],
        _group()[:3] + _group(ordinal=3)[3:],
        _group()[:3] + [{}],
    ],
)
def test_incomplete_or_duplicate(rows):
    with pytest.raises(ValueError):
        summarize(rows)


@pytest.mark.parametrize(
    "change",
    [
        dict(ordinal=True),
        dict(rep=0.0),
        dict(arm="baseline"),
        dict(passed=1),
        dict(valid=None),
        dict(input_tokens=-1),
        dict(input_tokens=False),
        dict(elapsed_ms=float("inf")),
        dict(cost_cny=float("nan")),
        dict(cost_cny=-1),
    ],
)
def test_invalid_field(change):
    rows = _group()
    rows[0].update(change)
    with pytest.raises(ValueError):
        summarize(rows)
