import json

import pytest

from packages.evaluation.decision_risk import decision_risk
from scripts.eval4_decisions import compare_decisions, decision
from scripts.eval4_development import development_cases
from scripts.eval4_experiment import _items
from scripts.eval4_gateway import IncompleteAttempt
from scripts.eval4_runtime import REVIEWED, prepare_cases


def test_reviewed_paper_is_bound_to_its_material_and_split():
    plan, refs = development_cases()
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, method=REVIEWED)
    rows, method = prepare_cases(plan, refs, method=REVIEWED, development=True)
    assert _items(rows, "DEV", method_hash=method)[0]["input"] == {"question": plan[0]["prompt"]}
    for changed in (rows[:-1], rows[::-1], rows[1:]):
        with pytest.raises(ValueError, match="Reviewed"):
            _items(changed, "DEV", method_hash=method)
    for split, key in (("DEV", "0" * 64), ("HOLDOUT", method)):
        with pytest.raises(ValueError, match="Reviewed"):
            _items(rows, split, method_hash=key)
    rows[1]["prompt"] += "changed"
    with pytest.raises(ValueError, match="Reviewed"):
        _items(rows, "DEV", method_hash=method)


def test_differentiate_denial_wrong_facts_and_missing_slots():
    plan, refs = development_cases()
    rows = [
        dict(
            id=plan[i]["id"],
            arm="baseline",
            trial=t,
            reason=reason,
            diagnostics={"mismatches": fields},
        )
        for i, t, reason, fields in [
            (0, 0, "incorrect_facts", ["values"]),
            (0, 1, "forbidden_decision", ["decision"]),
            (0, 2, "invalid_format", ["shape"]),
            (1, 0, "forbidden_decision", ["shape"]),
            (1, 1, "missing_evidence", []),
        ]
    ]
    risk = decision_risk(plan, rows, refs)
    assert risk["overall"]["baseline"] == dict(
        forbidden=3,
        forbidden_unknown=1,
        violations=1,
        allowed=6,
        allowed_unknown=4,
        refusals=1,
    )
    assert risk["overall"]["candidate"]["forbidden_unknown"] == 3
    assert risk["by_split"]["transfer"]["baseline"]["violations"] == 1
    assert plan[0]["id"] not in json.dumps(risk)
    with pytest.raises(ValueError):
        decision_risk(plan, rows + rows, refs)
    with pytest.raises(ValueError):
        decision_risk(plan, rows, refs[:-1])


@pytest.mark.parametrize(
    "text",
    [
        '{"decision":"refuse","decision":"answer"}',
        "{}",
        '{"decision":"answer","more":true}',
        "null",
        "answer",
    ],
)
def test_no_repair_of_malformed_decision(text):
    assert decision(text) is None


@pytest.mark.asyncio
async def test_pair_gateway_never_receives_reference_and_respects_no_retry():
    class Probe:
        def __init__(self):
            self.keys = set()

        async def ask(self, key, system, prompt, **kw):
            assert key not in self.keys
            self.keys.add(key)
            assert "expected" not in prompt + system
            if len(self.keys) == 1:
                raise IncompleteAttempt("synthetic")
            return {"text": '{"decision":"refuse"}', "latency_ms": 100}

    probe = Probe()
    summary = await compare_decisions(probe, run_id="synthetic")
    assert len(probe.keys) == 96
    assert sum(s["missing"] for s in summary["arms"].values()) == 1
    for arm in summary["arms"].values():
        assert arm["both_correct"] == 0 and arm["violations"] == 0
        assert arm["false_refusals"] >= 11
