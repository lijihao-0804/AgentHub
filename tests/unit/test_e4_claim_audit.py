import json

import pytest

from packages.evaluation.claim_audit import build_prompt, decide
from scripts.eval4_controls import build_controls, judge_input


def test_coverage_and_quotes_not_leaked():
    for row in build_controls():
        task = judge_input(row)
        _, s = build_prompt(task, atomic=True)
        raw = json.loads(s)
        assert set(raw) == {"prompt", "obligation", "sources", "units", "answer"}
        assert raw["units"] and raw["answer"] == row["answer"]


def test_false_addition_veto_and_abstention():
    task = {
        "answer": "仓库库存剩余三件。明天一定到货。",
        "evidence": {"status": "库存3", "plan": "尚未安排补货"},
    }
    good = {"verdict": "PASS", "sources": [1]}
    second = {"verdict": "FAIL", "sources": [2]}

    def audit():
        return decide(task, json.dumps({"claims": [good, second], "covers": True}), atomic=True)

    assert audit()["verdict"] == "FAIL"
    assert "库存" not in str(audit())
    second.update(verdict="UNKNOWN", sources=[])
    assert audit()["verdict"] == "UNKNOWN" and not audit()["invalid"]
    second.update(verdict="PASS", sources=[True])
    assert audit()["invalid"]
    second.update(sources=[3])
    assert audit()["invalid"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "{}",
        '{"covers":true,"claims":[]}',
        '{"covers":false,"covers":true,"claims":[{"verdict":"PASS","sources":[1]}]}',
    ],
)
def test_no_unverified_pass(text):
    task = {"answer": "是", "evidence": {"a": "是"}}
    assert decide(task, text, atomic=True)["invalid"]


@pytest.mark.asyncio
async def test_invalid_abstention_does_not_count(tmp_path):
    from scripts.eval4_calibrate import calibrate

    class Invalid:
        async def ask(self, *args, **kwargs):
            return {"text": "invalid", "cost_cny": "0", "latency_ms": 1}

    result = await calibrate(Invalid(), tmp_path, pilot=True)
    assert result["overall"]["candidate"]["unknown_retained"] == 0
    assert result["execution"]["invalid_by_arm"] == {"candidate": 4, "baseline": 4}
    with pytest.raises(FileExistsError):
        await calibrate(Invalid(), tmp_path, pilot=True)
