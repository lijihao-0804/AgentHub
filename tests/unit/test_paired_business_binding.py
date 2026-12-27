"""The new text collector schedule must not expand a legacy experiment's scope."""

import dataclasses
from copy import deepcopy
from types import SimpleNamespace

import pytest

from scripts import business_binding as b


def inputs(n=4):
    rows = [
        dict(id=f"q{i}", family=f"f{i}", domain="citation", sha256=b.digest(i)) for i in range(n)
    ]
    return rows, dict(
        build="1" * 40,
        model="fake",
        pricing=dict(input_price_per_1m=2, output_price_per_1m=8),
        max_cost_cny="10",
        method={"arms": {"B": "frozen", "C": "candidate"}},
        seed=29,
        paired=b.PairedDesign(n, 3, 5),
    )


def test_distinct_study_locked_order_and_external_projection():
    rows, kw = inputs()
    f = b.freeze(rows, **kw)
    assert f == b.freeze(rows[::-1], **kw)
    assert b._design(f) == kw["paired"]
    assert b._plan(f).method_hash == b.digest(f)
    for r in range(3):
        part = f["order"][r * 4 : r * 4 + 4]
        assert {x["id"] for x in part} == {x["id"] for x in rows}
        assert [x["order"] for x in part].count("BC") == 2
    assert all(
        x["input"] == {"question": "external-pair:" + r["sha256"]}
        for x, r in zip(b._items(rows, kw["paired"]), rows, strict=True)
    )
    for k, v in {"source": "public", "repetitions": 1, "turns": 2}.items():
        changed = dict(kw, paired=dataclasses.replace(kw["paired"], **{k: v}))
        assert b._plan(f).method_hash != b._plan(b.freeze(rows, **changed)).method_hash
    with pytest.raises(ValueError):
        b.freeze(rows, **{k: v for k, v in kw.items() if k != "paired"})


@pytest.mark.parametrize(
    "patch",
    [
        {"cases": 1},
        {"cases": 5},
        {"cases": 122},
        {"source": "agent_run"},
        {"repetitions": True},
        {"turns": 0},
        {"turns": 13},
    ],
)
def test_family_count_source_and_repeat_budget(patch):
    with pytest.raises(ValueError):
        dataclasses.replace(inputs()[1]["paired"], **patch)


def test_reject_repetition_mix_content_drift_or_identity_variants():
    rows, kw = inputs()
    order = b.freeze(rows, **kw)["order"]
    for change in (
        {"id": order[1]["id"]},
        {"repetition_index": False},
        {"order": "BB"},
        {"order": "CB" if order[0]["order"] == "BC" else "BC"},
    ):
        altered = deepcopy(order)
        altered[0].update(change)
        with pytest.raises(ValueError):
            b.freeze(rows, order=altered, **kw)
    for key in ("family", "sha256", "id"):
        altered = deepcopy(rows)
        altered[0][key] = rows[1][key]
        with pytest.raises(ValueError):
            b.freeze(altered, **kw)
    with pytest.raises(ValueError):
        b.freeze(rows, **dict(kw, method={"arms": {"A": 1, "B": 1, "C": 2}}))


def test_schedule_is_complete_and_never_fills_missing_slots():
    rows, kw = inputs()
    frozen = b.freeze(rows, **kw)
    variants = [
        SimpleNamespace(id=arm, label=arm, agent_version_id="pin", resolved_spec_hash="spec")
        for arm in "BC"
    ]
    slots = [
        {
            "case_key": r["id"],
            "variant_id": arm,
            "repetition_index": rep,
            "case_execution_key": b.digest([arm, r, rep]),
        }
        for arm in "BC"
        for r in rows
        for rep in range(3)
    ]

    def build(s):
        return b._schedule(frozen["order"], variants, s, kw["paired"])

    actual = build(slots[::-1])
    assert "".join(s["arm"] for s in actual) == "".join(b["order"] for b in frozen["order"])
    for tampered in (slots[1:], slots + [slots[0]], [slots[1]] + slots[1:]):
        with pytest.raises(ValueError):
            build(tampered)
