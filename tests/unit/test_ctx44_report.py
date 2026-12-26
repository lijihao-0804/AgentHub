"""Error buckets stay disjoint even when audit tags co-occur."""

import json
from copy import deepcopy

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx44_report import describe


def _rows():
    rows = []
    gold = dict(action="unknown", values=[], groups=[["e1"]], forbidden=["e2"])
    good = audit_response(
        '{"action":"unknown","value":"","refs":["e1"]}', gold=gold, visible=["e1", "e2"]
    )
    for i in range(100):
        for arm in ("baseline", "candidate"):
            for rep in range(3):
                rows.append(
                    dict(
                        arm=arm,
                        domain=("refund", "research", "education", "memory", "ledger")[i // 20],
                        ordinal=i,
                        family=f"private-case-{i // 2}",
                        rep=rep,
                        complete=True,
                        proposal_audit=deepcopy(good),
                        passed=True,
                        elapsed_ms=4,
                        first_ms=1,
                        input_tokens=6,
                        output_tokens=3,
                        cached_tokens=None,
                        cost_cny=0.001,
                    )
                )
    for i, body in enumerate(
        (
            '{"action":"answer","value":"42","refs":["e2"]}',
            "not_json",
            '{"action":"unknown","value":"","refs":["e2"]}',
        )
    ):
        rows[i].update(
            proposal_audit=audit_response(body, gold=gold, visible=["e1", "e2"]), passed=False
        )
    return rows


def test_first_failure_tags_are_not_additive_and_legacy_shape_is_unknown():
    rows = _rows()
    rows[6]["passed"] = False
    result = describe(rows, expected_actions=["unknown"] * 100)
    assert "private-case" not in json.dumps(result)
    diag = result["paired"]["overall"]["baseline"]["diagnostic"]
    assert diag["first_failure"] == {
        "format": 1,
        "action": 1,
        "proof": 1,
        "pass": 296,
        "execution": 1,
        "value": 0,
    }
    assert diag["invalid_shapes"] == {"unrecorded": 1}
    assert diag["overlapping_counts"]["forbidden"] == 2
    assert diag["overlapping_counts"]["unsupported_forbidden"] == 1
    assert diag["overlapping_counts"]["failed_despite_delivery"] == 4


@pytest.mark.parametrize(
    "field,value",
    [("domain", "secret"), ("proposal_shape", "secret"), ("passed", True), ("complete", 1)],
)
def test_private_or_inconsistent_fields_are_not_echoed(field, value):
    rows = _rows()
    rows[1][field] = value
    with pytest.raises(ValueError) as err:
        describe(rows, expected_actions=["unknown"] * 100)
    assert "secret" not in str(err.value)
