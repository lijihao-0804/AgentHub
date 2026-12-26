"""Test balanced, paired rollups without consuming a holdout."""

import pytest

from scripts.ctx43_protocol import ARMS
from scripts.ctx43_readout import summarize


def balanced():
    plan = [
        (d + str(n) + str(w), d, side, w)
        for d in ("refund", "research", "memory", "education", "ledger")
        for w in (960, 4096)
        for n in range(4)
        for side in ("a", "b")
    ]
    rows = []
    for i, (f, d, s, w) in enumerate(plan):
        for arm in ARMS[w]:
            for rep in range(3):
                seq = len(rows) + 1
                rows.append(
                    dict(
                        family=f,
                        domain=d,
                        side=s,
                        window=w,
                        ordinal=i,
                        dispatch=seq,
                        arm=arm,
                        rep=rep,
                        strategy=ARMS[w][arm],
                        passed=True,
                        complete=True,
                        required_kept=1,
                        required_total=1,
                        forbidden=False,
                        should_refuse=False,
                        refused=False,
                        correct_refusal=False,
                        attempts=0,
                        violations=0,
                        before=12,
                        estimated=12,
                        input_tokens=10,
                        output_tokens=3,
                        cost_cny=0.1,
                        first_ms=5,
                        elapsed_ms=10,
                        first_text_ms=3,
                        usage=[dict(stage="answer", cached_tokens=None)],
                        record=dict(scope=str(seq), request=str(seq)),
                        within_reserve=True,
                        write_count=0,
                        prohibited_proposal=False,
                        reconciled=False,
                        rejected_refs=False,
                        policy_input_cap=w,
                        position="front",
                        noise=14,
                        grading=dict(valid=True, action=True, value=True, evidence=True),
                    )
                )
    return plan, rows


def test_disjoint_cohorts_and_no_promotion_on_small_sample():
    plan, rows = balanced()
    result = summarize(rows, plan=plan)
    for window in result["windows"].values():
        assert window["block"]["overall"]["families"] == 20
        assert not window["eligible_for_review"]
        assert window["arms"]["candidate"]["by_cache"]["unknown"]["attempts"] == 120
    with pytest.raises(ValueError):
        summarize(rows[:-1], plan=plan)
    with pytest.raises(ValueError):
        summarize(rows[6:], plan=plan[1:])
    rows[1]["record"]["scope"] = rows[0]["record"]["scope"]
    with pytest.raises(ValueError, match="scope"):
        summarize(rows, plan=plan)
