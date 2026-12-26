import json
from pathlib import Path

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx45_delivery import summarize
from scripts.ctx45_protocol import ARMS, digest, preflight


@pytest.mark.asyncio
async def test_reconstruct_requires_correct_snapshot_and_bound_content():
    cases = json.loads(
        (
            Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
        ).read_text(encoding="utf8")
    )
    plan = await preflight(cases)
    kw = dict(case_digest=digest(cases), contracts_digest=digest(plan))
    rows = []
    for i, c in enumerate(cases):
        proposal = audit_response("{}", gold=c["gold"], visible=[])
        for arm, policy in ARMS[1536].items():
            for rep in range(3):
                rows.append(
                    dict(
                        ordinal=i,
                        rep=rep,
                        arm=arm,
                        domain=c["domain"],
                        side=c["side"],
                        expected_action=c["gold"]["action"],
                        family=c["family"],
                        proposal_audit=proposal,
                        invalid_reason="fields",
                        passed=False,
                        complete=True,
                        strategy=policy,
                        secret="never-emit",
                    )
                )
    result = await summarize(cases, rows[::-1], **kw)
    assert sum(v["tied"] for v in result["overall"].values()) == 20
    payload = json.dumps(result)
    assert "never-emit" not in payload and cases[0]["family"] not in payload
    with pytest.raises(ValueError):
        await summarize(cases, rows, **dict(kw, contracts_digest="wrong"))
    rows[0]["complete"] = False
    with pytest.raises(ValueError):
        await summarize(cases, rows, **kw)
    rows[0]["complete"] = True
    cases[0]["question"] += "?"
    with pytest.raises(ValueError):
        await summarize(cases, rows, **kw)
