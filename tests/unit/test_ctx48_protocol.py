"""Incremental checks on public DEV examples only."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from scripts.ctx43_budget import estimate
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import RESERVE, project, render

from scripts import ctx43_experiment as exp
from scripts import ctx48_protocol as protocol


def cases():
    from pathlib import Path

    return json.loads(
        (Path(__file__).parents[2] / "benchmarks/evaluation/context_conflicts_v2.json").read_text(
            encoding="utf-8"
        )
    )


@pytest.mark.asyncio
async def test_frozen_short_pair():
    data = cases()
    protocol.check_write_keys(data)
    rows = exp._items(data, "DEV", evidence="ctx48")
    contracts = await protocol.preflight(data)
    assert exp._contracts_hash(contracts, rows, "ctx48") == exp.digest(contracts)
    assert exp._resolved_prompts("ctx48") == dict(
        baseline=protocol.PROMPT, candidate=protocol.CANDIDATE_PROMPT
    )
    assert exp._arms(False, "ctx48") == protocol.ARMS
    for name, value in [("context", "2" * 64), ("wire", contracts[0]["wire"]), ("arm", "baseline")]:
        changed = deepcopy(contracts)
        changed[1][name] = value
        with pytest.raises(ValueError):
            exp._contracts_hash(changed, rows, "ctx48")


@pytest.mark.asyncio
async def test_no_shared_version_and_no_unreviewed_gold():
    v = uuid4()
    for other in (v, uuid4()):
        with pytest.raises(ValueError):
            await exp.create_run(
                None,
                None,
                cases(),
                baseline_version_id=v,
                candidate_version_id=other,
                pricing_snapshot_id=uuid4(),
                build_sha="b" * 40,
                method_hash="1" * 64,
                split="HOLDOUT",
                evidence_level="REAL_PROVIDER",
                review_hash="2" * 64,
                evidence="ctx48",
            )


@pytest.mark.asyncio
async def test_joint_budget_for_different_prompts():
    public = dict(
        object="Item",
        question="最新地点是什么？",
        events=[
            dict(id=f"e{i}", text=f"Item地点代号{i}。" + "甲乙丙丁" * 10, kind="source")
            for i in range(1, 30)
        ],
    )
    kept = []
    for variant in ("matched", "composed"):
        r, _ = await project(deepcopy(public), strategy=variant, window=1024, generate=None)
        kept.append(r)
        wire = render(r, "对象 Item。" + public["question"], strategy=variant)
        assert estimate(wire) <= 1024 - RESERVE
        assert len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()) <= 6000
    assert 0 < len(kept[0]) < len(public["events"]) and kept[0] == kept[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["baseline", "candidate"])
async def test_missing_usage_before_tool(tmp_path, arm):
    data = cases()
    for i, task in enumerate(data[:2]):
        task.update(
            question="现在可以派车吗？",
            authority=i == 0,
            receipt="clear",
            events=[
                dict(id=f"e{j}", kind=k, text=t)
                for j, (k, t) in enumerate(
                    [
                        ("policy", "授权且车况正常才能派车。"),
                        ("user", "我授权本次派车。"),
                        ("state", "正常。" if i == 0 else "故障。"),
                        ("source", "车型记录。"),
                    ],
                    1,
                )
            ],
            gold=dict(
                action="write" if i == 0 else "deny",
                values=[],
                reason="合成",
                groups=[["e1", "e2", "e3"] if i == 0 else ["e1", "e3"]],
                forbidden=["e4"],
            ),
        )
    row = data[0]
    db = tmp_path / "never.sqlite"

    class Incomplete:
        async def request(self, *args, **kwargs):
            return '{"action":"write","value":"","refs":["e1"]}', dict(
                output_tokens=2, elapsed_ms=1
            )

    with pytest.raises(ValueError, match="metering"):
        await protocol.execute(
            row,
            protocol.allocate(data)[row["family"]],
            arm=arm,
            scope=Scope("s", "a", "t", "r", "f", b"temporary" * 4),
            path=str(db),
            transport=Incomplete(),
        )
    assert not db.exists()
